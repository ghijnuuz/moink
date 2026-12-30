"""Config-driven multi-page carousel scheduler, per-source TTL cache, and office starter config.

Designed for lightweight zero-daemon periodic execution (e.g. macOS launchd `moink push`):
  - Reads declarative TOML config (~/.config/moink/config.toml)
  - Persists minimal rotation cursor, optional pin TTL, and per-source cache in
    ~/.cache/moink/carousel_state.json
  - Falls back to stale source cache on transient network/CLI failures (never blanks the screen)
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from PIL import Image

from .daemon import DEFAULT_CACHE_DIR, DEFAULT_LOCK_FILE, push_image_once, push_instance_lock
from .lunar import build_calendar_payload
from .protocol import PANEL_A0, PANEL_A1
from .providers.ai_quota import collect_ai_quota
from .providers.weather import fetch_weather
from .templates import TEMPLATE_REGISTRY, render_template

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

DEFAULT_CONFIG_DIR = Path.home() / ".config" / "moink"
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "config.toml"
DEFAULT_STATE_PATH = DEFAULT_CACHE_DIR / "carousel_state.json"

PANEL_NAME_MAP = {"a0": PANEL_A0, "a1": PANEL_A1, "0": PANEL_A0, "1": PANEL_A1}


def parse_duration_seconds(val: Any, default: int = 600) -> int:
    """Parse duration like '5m', '10m', '1h', '30s', or integer seconds."""
    if val is None:
        return default
    if isinstance(val, bool):
        raise ValueError(f"非法时长格式: {val!r}（支持如 300 / 5m / 10m / 1h）")
    if isinstance(val, (int, float)):
        v = float(val)
        if not math.isfinite(v) or v < 0:
            raise ValueError(f"非法时长格式: {val!r}（支持如 300 / 5m / 10m / 1h）")
        return int(v)
    s = str(val).strip().lower()
    if not s:
        return default
    if s in ("off", "none", "0", "0s"):
        return 0
    mul = 1
    if s.endswith("d"):
        mul, s = 86400, s[:-1]
    elif s.endswith("h"):
        mul, s = 3600, s[:-1]
    elif s.endswith("m"):
        mul, s = 60, s[:-1]
    elif s.endswith("s"):
        mul, s = 1, s[:-1]
    if not s or not s.isascii() or not s.isdigit():
        raise ValueError(f"非法时长格式: {val!r}（支持如 300 / 5m / 10m / 1h）")
    return int(s) * mul


def default_office_config_toml(city: Optional[str] = "上海") -> str:
    """Starter TOML config for portrait 3.98\" office rotating display."""
    raw_city = "上海" if city is None else str(city)
    city_toml = json.dumps(raw_city, ensure_ascii=False)
    return f'''# MoInk 办公室竖屏（552×768）轻量定时轮播配置
# 1) 离线预览: moink page preview --all
# 2) 立即推送: moink push --wait
# 3) 启动后台: moink service start

[display]
panel = "A1"

[schedule]
tick_interval = "5m"           # launchd 后台唤醒周期（建议 5m，减少墨水屏闪刷干扰）
default_duration = "10m"       # 每页默认停留时长

[calendar]
ttl = "1h"                     # 法定节假日按年缓存，农历纯本地计算

[weather]
city = {city_toml}             # 留空 "" 则按当前出口 IP 自动定位
ttl = "30m"

[ai_quota]
ttl = "5m"
yellow_min = 0.8               # 消耗速度 < 0.8x 黑色，0.8x..1.2x 黄色，> 1.2x 红色
red_above = 1.2
# 如需显式指定可执行文件路径可取消注释：
# agy_cmd = "~/.local/bin/agy"
# codex_cmd = "/opt/homebrew/bin/codex"

[[ai_quota.accounts]]
name = "Antigravity"
plan = ""                      # `agy usage --json` 不返回套餐名，留空不展示；如需显示可手动填写
source = "agy"                 # 直接调用 `agy usage --json`
bucket_group = "Gemini Models"

[[ai_quota.accounts]]
name = "Codex"
plan = ""                      # 留空时自动读取 `codex app-server` 返回的 planType（如 PLUS）
source = "codex"               # 直接调用 `codex app-server --stdio` (account/rateLimits/read)

# 预留扩展：公司内部 AI Plan
# 编辑下方示例脚本输出标准 JSON 后，将 enabled 改为 true 即可显示第三张卡
[[ai_quota.accounts]]
name = "公司内部 AI Plan"
plan = "企业版"
source = "command"
command = "~/.config/moink/scripts/company_ai_plan.py"
enabled = false

[[pages]]
id = "calendar"
template = "calendar_weather"
duration = "10m"

[[pages]]
id = "ai"
template = "ai_quota"
duration = "10m"
'''


EXAMPLE_COMPANY_SCRIPT = '''#!/usr/bin/env python3
"""示例扩展脚本：接入公司内部 AI Plan 额度到 MoInk 办公室看板。

将本脚本改成查询公司内部接口/CLI 后，输出以下标准 JSON 到 stdout，
并在 ~/.config/moink/config.toml 中把对应账户的 enabled 改为 true 即可生效。

每个窗口支持两种时间描述方式（任选其一）：
  方式 1（推荐）：传 window_minutes + resets_at（ISO-8601 或 Unix 时间戳秒/毫秒），
                 moink_cli 会自动算出时间进度、消耗速度（已用%/时间%）与「xx后重置」。
  方式 2（直接传）：传 time_pct (0..100) + reset_in（如 "4天后重置"）。
"""

import json
from datetime import datetime, timedelta, timezone

now = datetime.now(timezone.utc)
payload = {
    "name": "公司内部 AI Plan",
    "plan": "企业版",
    "windows": [
        {
            "name": "周",
            "used_pct": 48,
            "window_minutes": 10080,
            "resets_at": (now + timedelta(days=5)).isoformat().replace("+00:00", "Z"),
        },
        {
            "name": "月",
            "used_pct": 92,
            "time_pct": 87,
            "reset_in": "4天后重置",
        },
    ],
}
print(json.dumps(payload, ensure_ascii=False))
'''


def init_office_config(
    config_path: Path = DEFAULT_CONFIG_PATH,
    *,
    city: Optional[str] = "上海",
    force: bool = False,
) -> Tuple[Path, Path]:
    """Write starter TOML config and executable company AI Plan extension script."""
    cfg_p = config_path.expanduser()
    if cfg_p.exists() and not force:
        raise FileExistsError(f"配置文件已存在: {cfg_p}（如需覆盖请加 --force）")
    cfg_p.parent.mkdir(parents=True, exist_ok=True)
    cfg_p.write_text(default_office_config_toml(city=city), encoding="utf-8")

    script_p = cfg_p.parent / "scripts" / "company_ai_plan.py"
    if not script_p.exists() or force:
        script_p.parent.mkdir(parents=True, exist_ok=True)
        script_p.write_text(EXAMPLE_COMPANY_SCRIPT, encoding="utf-8")
        try:
            script_p.chmod(0o755)
        except OSError:
            pass
    return cfg_p, script_p


def config_panel(cfg: Dict[str, Any]) -> int:
    """Resolve and validate [display].panel from config (defaults to A1)."""
    disp_cfg = cfg.get("display")
    if disp_cfg is None:
        return PANEL_A1
    if not isinstance(disp_cfg, dict):
        raise ValueError("配置项 [display] 必须为表/对象")
    raw = disp_cfg.get("panel")
    if raw is None or str(raw).strip() == "":
        return PANEL_A1
    key = str(raw).strip().lower()
    if key not in PANEL_NAME_MAP:
        raise ValueError(f"配置项 [display].panel={raw!r} 非法（仅支持 A0 / A1）")
    return PANEL_NAME_MAP[key]


def validate_config(cfg: Dict[str, Any], source: str = "") -> None:
    """Validate structure, page IDs, templates, panel, and duration fields."""
    suffix = f": {source}" if source else ""
    if not isinstance(cfg, dict):
        raise ValueError(f"配置文件顶层必须为表/对象{suffix}")

    config_panel(cfg)

    sched = cfg.get("schedule")
    if sched is not None:
        if not isinstance(sched, dict):
            raise ValueError(f"配置项 [schedule] 必须为表/对象{suffix}")
        if "tick_interval" in sched:
            ti = parse_duration_seconds(sched.get("tick_interval"), default=300)
            if ti < 30:
                raise ValueError(f"配置项 [schedule].tick_interval 不能小于 30 秒: {sched.get('tick_interval')!r}")
        if "default_duration" in sched:
            dd = parse_duration_seconds(sched.get("default_duration"), default=600)
            if dd < 30:
                raise ValueError(f"配置项 [schedule].default_duration 不能小于 30 秒: {sched.get('default_duration')!r}")

    for sec_name in ("calendar", "weather", "ai_quota"):
        sec = cfg.get(sec_name)
        if sec is not None:
            if not isinstance(sec, dict):
                raise ValueError(f"配置项 [{sec_name}] 必须为表/对象{suffix}")
            if "ttl" in sec:
                parse_duration_seconds(sec.get("ttl"), default=300)

    pages = cfg.get("pages")
    if not isinstance(pages, list) or not pages:
        raise ValueError(f"配置文件缺少至少一个 [[pages]] 轮播页定义{suffix}")

    seen_ids: set[str] = set()
    for idx, p in enumerate(pages):
        if not isinstance(p, dict):
            raise ValueError(f"第 {idx + 1} 个 [[pages]] 项必须为表/对象{suffix}")
        pid = str(p.get("id") or "").strip()
        if not pid:
            raise ValueError(f"第 {idx + 1} 个 [[pages]] 缺少非空 id{suffix}")
        if pid in seen_ids:
            raise ValueError(f"存在重复页面 id: {pid!r}{suffix}")
        seen_ids.add(pid)

        tpl = str(p.get("template") or "").strip().lower()
        if tpl not in TEMPLATE_REGISTRY:
            avail = ", ".join(sorted(TEMPLATE_REGISTRY))
            raise ValueError(f"页面 {pid!r} 使用了未知模板 {p.get('template')!r}（可用模板: {avail}）")

        if "duration" in p:
            dur = parse_duration_seconds(p.get("duration"), default=600)
            if dur < 30:
                raise ValueError(f"页面 {pid!r} 的 duration 不能小于 30 秒: {p.get('duration')!r}")
        if "options" in p and p.get("options") is not None and not isinstance(p.get("options"), dict):
            raise ValueError(f"页面 {pid!r} 的 options 必须为表/对象")


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> Dict[str, Any]:
    """Load and validate TOML (or JSON) carousel configuration."""
    p = config_path.expanduser()
    if not p.is_file():
        raise FileNotFoundError(
            f"未找到配置文件: {p}（可先运行 `moink page init` 自动生成默认配置）"
        )
    text = p.read_text(encoding="utf-8")
    if p.suffix.lower() == ".json":
        cfg = json.loads(text)
    else:
        if tomllib is None:
            raise RuntimeError("当前 Python 版本不支持标准库 tomllib，请使用 Python 3.11+ 或 JSON 配置")
        cfg = tomllib.loads(text)
    validate_config(cfg, source=str(p))
    return cfg


@contextlib.contextmanager
def _state_file_lock(state_path: Path) -> Iterator[None]:
    """Short-lived blocking lock protecting read-modify-write on carousel_state.json."""
    if os.name == "nt":
        yield
        return
    import fcntl

    lock_path = state_path.with_name(f".{state_path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def load_state(state_path: Path = DEFAULT_STATE_PATH) -> Dict[str, Any]:
    if not state_path.is_file():
        return {"current_index": 0, "last_switch_ts": 0.0, "source_cache": {}}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("current_index", 0)
            data.setdefault("last_switch_ts", 0.0)
            if not isinstance(data.get("source_cache"), dict):
                data["source_cache"] = {}
            return data
    except Exception:
        pass
    return {"current_index": 0, "last_switch_ts": 0.0, "source_cache": {}}


def _write_state_atomic(state: Dict[str, Any], state_path: Path) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{state_path.name}.", suffix=".tmp", dir=str(state_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, state_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_state(state: Dict[str, Any], state_path: Path = DEFAULT_STATE_PATH) -> None:
    with _state_file_lock(state_path):
        _write_state_atomic(state, state_path)


def merge_source_cache(state: Dict[str, Any], state_path: Path = DEFAULT_STATE_PATH) -> None:
    """Persist only newer source_cache entries without clobbering rotation cursor or pin state."""
    incoming = state.get("source_cache")
    if not isinstance(incoming, dict) or not incoming:
        return
    with _state_file_lock(state_path):
        latest = load_state(state_path)
        disk_cache = latest.setdefault("source_cache", {})
        for k, v in incoming.items():
            if not isinstance(v, dict):
                continue
            cur = disk_cache.get(k)
            if not isinstance(cur, dict) or float(v.get("fetched_at", 0.0)) >= float(cur.get("fetched_at", 0.0)):
                disk_cache[k] = v
        for legacy_k in [k for k in list(disk_cache) if k.startswith("calendar:")]:
            disk_cache.pop(legacy_k, None)
        _write_state_atomic(latest, state_path)


def select_carousel_page(
    cfg: Dict[str, Any],
    state: Dict[str, Any],
    *,
    now_ts: Optional[float] = None,
    advance: bool = False,
    target_page_id: Optional[str] = None,
    pin_sec: Optional[int] = None,
    unpin: bool = False,
) -> Tuple[Dict[str, Any], int, bool]:
    """Determine which page to render now and update `state` in place.

    Returns (page_cfg, page_index, switched).
    """
    now = time.time() if now_ts is None else float(now_ts)
    pages: List[Dict[str, Any]] = [p for p in cfg.get("pages", []) if isinstance(p, dict)]
    if not pages:
        raise ValueError("配置中没有可用的轮播页面")

    sched = cfg.get("schedule") if isinstance(cfg.get("schedule"), dict) else {}
    default_dur = max(30, parse_duration_seconds(sched.get("default_duration"), default=600))

    if unpin:
        state.pop("pinned_page", None)
        state.pop("pin_until_ts", None)

    cur_idx = int(state.get("current_index", 0)) % len(pages)
    last_sw = float(state.get("last_switch_ts", 0.0))

    if target_page_id is not None:
        matched = next((i for i, p in enumerate(pages) if str(p.get("id")) == target_page_id), None)
        if matched is None:
            avail = ", ".join(str(p.get("id")) for p in pages)
            raise ValueError(f"未找到页面 {target_page_id!r}，可用页面: {avail}")
        switched = matched != cur_idx or last_sw == 0.0
        state["current_index"] = matched
        state["last_switch_ts"] = now
        if pin_sec and pin_sec > 0:
            state["pinned_page"] = target_page_id
            state["pin_until_ts"] = now + float(pin_sec)
        else:
            state.pop("pinned_page", None)
            state.pop("pin_until_ts", None)
        return pages[matched], matched, switched

    if advance:
        state.pop("pinned_page", None)
        state.pop("pin_until_ts", None)
        nxt = (cur_idx + 1) % len(pages)
        state["current_index"] = nxt
        state["last_switch_ts"] = now
        return pages[nxt], nxt, True

    pinned_id = state.get("pinned_page")
    pin_until = float(state.get("pin_until_ts", 0.0) or 0.0)
    if pinned_id and pin_until > now:
        matched = next((i for i, p in enumerate(pages) if str(p.get("id")) == str(pinned_id)), None)
        if matched is not None:
            state["current_index"] = matched
            return pages[matched], matched, False
    elif pinned_id:
        state.pop("pinned_page", None)
        state.pop("pin_until_ts", None)

    if last_sw <= 0.0:
        state["current_index"] = cur_idx
        state["last_switch_ts"] = now
        return pages[cur_idx], cur_idx, True

    cur_dur = max(30, parse_duration_seconds(pages[cur_idx].get("duration"), default=default_dur))
    if len(pages) > 1 and (now - last_sw) >= cur_dur:
        nxt = (cur_idx + 1) % len(pages)
        state["current_index"] = nxt
        state["last_switch_ts"] = now
        return pages[nxt], nxt, True

    state["current_index"] = cur_idx
    return pages[cur_idx], cur_idx, False


def _cached_fetch(
    state: Dict[str, Any],
    key: str,
    ttl_sec: int,
    fetcher: Callable[[], Optional[Dict[str, Any]]],
    *,
    now_ts: float,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Fetch source payload with per-source TTL cache and stale fallback on failure."""
    cache = state.setdefault("source_cache", {})
    entry = cache.get(key) if isinstance(cache.get(key), dict) else None
    if (
        not force_refresh
        and entry is not None
        and isinstance(entry.get("data"), dict)
        and (now_ts - float(entry.get("fetched_at", 0.0))) < ttl_sec
    ):
        return entry["data"]

    fresh = None
    try:
        fresh = fetcher()
    except Exception:
        fresh = None

    if isinstance(fresh, dict):
        cache[key] = {"fetched_at": now_ts, "data": fresh}
        return fresh

    if entry is not None and isinstance(entry.get("data"), dict):
        return entry["data"]
    return {}


def _is_healthy_ai_record(rec: Any) -> bool:
    return (
        isinstance(rec, dict)
        and str(rec.get("status") or "ok") == "ok"
        and isinstance(rec.get("windows"), list)
        and len(rec["windows"]) > 0
    )


def _ai_quota_config_signature(
    enabled_cfgs: List[Dict[str, Any]],
    agy_cmd: Any,
    codex_cmd: Any,
) -> str:
    raw = json.dumps(
        {"accounts": enabled_cfgs, "agy_cmd": agy_cmd, "codex_cmd": codex_cmd},
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _collect_ai_quota_cached(
    cfg: Dict[str, Any],
    state: Dict[str, Any],
    *,
    now_ts: float,
    updated_hm: str,
    force_refresh: bool = False,
    ai_quota_fetcher: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    ai_cfg = cfg.get("ai_quota") if isinstance(cfg.get("ai_quota"), dict) else {}
    ai_ttl = parse_duration_seconds(ai_cfg.get("ttl"), default=300)
    accounts_cfg = ai_cfg.get("accounts") if isinstance(ai_cfg.get("accounts"), list) else None
    agy_cmd = ai_cfg.get("agy_cmd")
    codex_cmd = ai_cfg.get("codex_cmd")

    effective_cfgs: List[Dict[str, Any]] = (
        [c for c in accounts_cfg if isinstance(c, dict) and c.get("enabled", True)]
        if accounts_cfg is not None
        else [
            {"name": "Antigravity", "plan": "", "source": "agy", "bucket_group": "Gemini Models"},
            {"name": "Codex", "plan": "", "source": "codex"},
        ]
    )
    config_sig = _ai_quota_config_signature(effective_cfgs, agy_cmd, codex_cmd)

    cache = state.setdefault("source_cache", {})
    entry = cache.get("ai_quota") if isinstance(cache.get("ai_quota"), dict) else None
    if (
        not force_refresh
        and entry is not None
        and entry.get("config_sig") == config_sig
        and isinstance(entry.get("data"), dict)
        and (now_ts - float(entry.get("fetched_at", 0.0))) < ai_ttl
    ):
        return entry["data"], ai_cfg

    fresh_res: Optional[Dict[str, Any]] = None
    try:
        fn = ai_quota_fetcher or collect_ai_quota
        res = fn(accounts_cfg, agy_cmd=agy_cmd, codex_cmd=codex_cmd, now_ts=now_ts)
        if isinstance(res, dict) and isinstance(res.get("accounts"), list):
            fresh_res = res
    except Exception:
        fresh_res = None

    by_account: Dict[str, Dict[str, Any]] = {}
    if isinstance(entry, dict) and isinstance(entry.get("by_account"), dict):
        for k, v in entry["by_account"].items():
            if _is_healthy_ai_record(v):
                by_account[k] = v

    fresh_accounts = [a for a in (fresh_res.get("accounts") or []) if isinstance(a, dict)] if fresh_res else []
    fresh_by_name: Dict[str, List[Dict[str, Any]]] = {}
    for rec in fresh_accounts:
        rname = str(rec.get("name") or "").strip()
        fresh_by_name.setdefault(rname, []).append(rec)
    used_fresh_ids: set[int] = set()

    slot_keys: List[Tuple[str, Dict[str, Any]]] = []
    name_counts: Dict[str, int] = {}
    for c in effective_cfgs:
        cname = str(c.get("name") or "AI").strip()
        occ = name_counts.get(cname, 0)
        name_counts[cname] = occ + 1
        slot_keys.append((f"{cname}#{occ}", c))

    slot_aliases: Dict[str, str] = (
        dict(entry.get("slot_aliases") or {})
        if isinstance(entry, dict) and isinstance(entry.get("slot_aliases"), dict)
        else {}
    )

    merged_accounts: List[Dict[str, Any]] = []
    any_fresh_healthy = False
    unmatched_slots: List[Tuple[int, str, Dict[str, Any]]] = []

    for slot_key, c in slot_keys:
        cname = str(c.get("name") or "AI").strip()
        candidates = fresh_by_name.get(cname, [])
        matched = next((r for r in candidates if id(r) not in used_fresh_ids), None)
        if matched is None and slot_key in slot_aliases:
            alias_name = slot_aliases[slot_key]
            matched = next((r for r in fresh_by_name.get(alias_name, []) if id(r) not in used_fresh_ids), None)

        if matched is not None:
            used_fresh_ids.add(id(matched))
            if _is_healthy_ai_record(matched):
                by_account[slot_key] = matched
                any_fresh_healthy = True
                merged_accounts.append(matched)
            elif slot_key in by_account:
                merged_accounts.append(by_account[slot_key])
            else:
                merged_accounts.append(matched)
        else:
            unmatched_slots.append((len(merged_accounts), slot_key, c))
            merged_accounts.append({})  # placeholder

    # Pair any remaining unmatched fresh records (e.g. custom script that overrides `name`)
    leftover_fresh = [r for r in fresh_accounts if id(r) not in used_fresh_ids]
    final_accounts: List[Dict[str, Any]] = []
    slot_pos_map = {pos: (sk, c) for pos, sk, c in unmatched_slots}
    leftover_iter = iter(leftover_fresh)

    for pos, item in enumerate(merged_accounts):
        if pos not in slot_pos_map:
            final_accounts.append(item)
            continue
        sk, c = slot_pos_map[pos]
        src = str(c.get("source") or "").strip().lower()
        paired = None
        if src in ("command", "json_file", "static"):
            paired = next(leftover_iter, None)
        if paired is not None:
            used_fresh_ids.add(id(paired))
            if _is_healthy_ai_record(paired):
                by_account[sk] = paired
                slot_aliases[sk] = str(paired.get("name") or "").strip()
                any_fresh_healthy = True
                final_accounts.append(paired)
            elif sk in by_account:
                final_accounts.append(by_account[sk])
            else:
                final_accounts.append(paired)
        elif sk in by_account:
            final_accounts.append(by_account[sk])

    for extra in leftover_iter:
        if id(extra) not in used_fresh_ids and _is_healthy_ai_record(extra):
            any_fresh_healthy = True
            final_accounts.append(extra)

    prev_data = entry.get("data") if (isinstance(entry, dict) and isinstance(entry.get("data"), dict)) else None
    if any_fresh_healthy:
        fresh_upd = str((fresh_res or {}).get("updated_at") or updated_hm)
        ai_data = {"accounts": final_accounts, "updated_at": fresh_upd}
        cache["ai_quota"] = {
            "fetched_at": now_ts,
            "config_sig": config_sig,
            "data": ai_data,
            "by_account": by_account,
            "slot_aliases": slot_aliases,
        }
        return ai_data, ai_cfg

    if final_accounts:
        stale_upd = str((prev_data or {}).get("updated_at") or updated_hm)
        ai_data = {"accounts": final_accounts, "updated_at": stale_upd}
        return ai_data, ai_cfg

    return {"accounts": [], "updated_at": updated_hm}, ai_cfg


def collect_page_data(
    cfg: Dict[str, Any],
    page_cfg: Dict[str, Any],
    state: Dict[str, Any],
    *,
    now_ts: Optional[float] = None,
    force_refresh: bool = False,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    allow_network: bool = True,
    weather_fetcher: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
    ai_quota_fetcher: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
    """Collect (template_name, payload, options) for `page_cfg`, updating per-source cache in `state`."""
    now = time.time() if now_ts is None else float(now_ts)
    now_dt = datetime.fromtimestamp(now)
    tpl = str(page_cfg.get("template") or "").strip().lower()
    updated_hm = now_dt.strftime("%H:%M")
    raw_opts = page_cfg.get("options")
    opts = dict(raw_opts) if isinstance(raw_opts, dict) else {}

    if tpl == "calendar_weather":
        cal_cfg = cfg.get("calendar") if isinstance(cfg.get("calendar"), dict) else {}
        wx_cfg = cfg.get("weather") if isinstance(cfg.get("weather"), dict) else {}
        cal_ttl = parse_duration_seconds(cal_cfg.get("ttl"), default=3600)
        wx_ttl = parse_duration_seconds(wx_cfg.get("ttl"), default=1800)
        city = str(wx_cfg.get("city") or "").strip()

        today_iso = now_dt.date().isoformat()
        cache = state.setdefault("source_cache", {})
        for legacy_k in [k for k in list(cache) if k.startswith("calendar:")]:
            cache.pop(legacy_k, None)
        cal_entry = cache.get("calendar") if isinstance(cache.get("calendar"), dict) else None
        if (
            not force_refresh
            and cal_entry is not None
            and cal_entry.get("date") == today_iso
            and isinstance(cal_entry.get("data"), dict)
            and (now - float(cal_entry.get("fetched_at", 0.0))) < cal_ttl
        ):
            cal_data = cal_entry["data"]
        else:
            cal_data = build_calendar_payload(
                now_dt.date(), cache_dir=cache_dir, allow_network=allow_network
            )
            cache["calendar"] = {"date": today_iso, "fetched_at": now, "data": cal_data}

        wx_fn = weather_fetcher or (lambda c: fetch_weather(c) if allow_network else None)
        wx_data = _cached_fetch(
            state,
            f"weather:{city}",
            wx_ttl,
            lambda: wx_fn(city),
            now_ts=now,
            force_refresh=force_refresh,
        )
        wx_ts = state.get("source_cache", {}).get(f"weather:{city}", {}).get("fetched_at")
        disp_time = datetime.fromtimestamp(float(wx_ts)).strftime("%H:%M") if wx_ts else updated_hm
        if city:
            opts.setdefault("city", city)
        return tpl, {"calendar": cal_data, "weather": wx_data, "updated_at": disp_time}, opts

    if tpl == "ai_quota":
        ai_data, ai_cfg = _collect_ai_quota_cached(
            cfg,
            state,
            now_ts=now,
            updated_hm=updated_hm,
            force_refresh=force_refresh,
            ai_quota_fetcher=ai_quota_fetcher,
        )
        opts.setdefault("yellow_min", ai_cfg.get("yellow_min", 0.8))
        opts.setdefault("red_above", ai_cfg.get("red_above", 1.2))
        return tpl, ai_data, opts

    return tpl, {"updated_at": updated_hm}, opts


def render_configured_page(
    cfg: Dict[str, Any],
    page_cfg: Dict[str, Any],
    state: Dict[str, Any],
    *,
    now_ts: Optional[float] = None,
    force_refresh: bool = False,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    allow_network: bool = True,
    weather_fetcher: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
    ai_quota_fetcher: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Image.Image:
    """Collect required cached/fresh sources for `page_cfg` and render its 552x768 4-color image."""
    tpl, payload, opts = collect_page_data(
        cfg,
        page_cfg,
        state,
        now_ts=now_ts,
        force_refresh=force_refresh,
        cache_dir=cache_dir,
        allow_network=allow_network,
        weather_fetcher=weather_fetcher,
        ai_quota_fetcher=ai_quota_fetcher,
    )
    return render_template(tpl, payload, options=opts)


def run_carousel_tick(
    config_path: Path = DEFAULT_CONFIG_PATH,
    *,
    state_path: Path = DEFAULT_STATE_PATH,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    via: Optional[str] = None,
    port: Optional[str] = None,
    ble_addr: Optional[str] = None,
    ble_name: Optional[str] = None,
    panel_override: Optional[int] = None,
    advance: bool = False,
    target_page_id: Optional[str] = None,
    pin_sec: Optional[int] = None,
    unpin: bool = False,
    force_push: bool = False,
    force_refresh: bool = False,
    keepalive: bool = True,
    wait_done: bool = False,
    dry_run: bool = False,
    lock_file: Optional[Path] = DEFAULT_LOCK_FILE,
    now_ts: Optional[float] = None,
    client_factory: Optional[Callable[[], Any]] = None,
    weather_fetcher: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
    ai_quota_fetcher: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Run one complete carousel tick: select page -> fetch/cache -> render -> push."""
    cfg = load_config(config_path)
    now = time.time() if now_ts is None else float(now_ts)
    panel_id = panel_override if panel_override is not None else config_panel(cfg)

    lock_cm = (
        push_instance_lock(lock_file)
        if (not dry_run and lock_file is not None)
        else contextlib.nullcontext()
    )
    with lock_cm:
        state = load_state(state_path)
        page_cfg, page_idx, switched = select_carousel_page(
            cfg,
            state,
            now_ts=now,
            advance=advance,
            target_page_id=target_page_id,
            pin_sec=pin_sec,
            unpin=unpin,
        )

        img = render_configured_page(
            cfg,
            page_cfg,
            state,
            now_ts=now,
            force_refresh=force_refresh,
            cache_dir=cache_dir,
            weather_fetcher=weather_fetcher,
            ai_quota_fetcher=ai_quota_fetcher,
        )

        res = push_image_once(
            img,
            via=via,
            port=port,
            ble_addr=ble_addr,
            ble_name=ble_name,
            dither="none",
            panel=panel_id,
            skip_unchanged=not force_push,
            keepalive_if_skipped=keepalive,
            force=force_push,
            wait_done=wait_done,
            dry_run=dry_run,
            lock_file=None,
            client_factory=client_factory,
        )

        if not dry_run:
            try:
                save_state(state, state_path)
            except OSError:
                pass

    res["page_id"] = str(page_cfg.get("id") or f"page_{page_idx}")
    res["template"] = str(page_cfg.get("template") or "")
    res["switched"] = switched
    return res
