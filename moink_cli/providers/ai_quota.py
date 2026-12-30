"""Standalone AI account quota provider (no Orca runtime dependency).

Fetches live rate limits directly from each tool's official local CLI protocol:
  - Antigravity (`source = "agy"`): `agy usage --json`
  - Codex (`source = "codex"`): `codex app-server --stdio` (`account/rateLimits/read`)
  - Extensible company / custom plans (`source = "command"` | `"json_file"` | `"static"`)

Never exposes personal emails, account IDs, tokens, or raw stderr to rendered output.
"""

from __future__ import annotations

import json
import math
import os
import select
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_UNSET = object()


def resolve_agy_bin(explicit: Optional[str] = None) -> Optional[str]:
    """Resolve `agy` executable (safe under minimal macOS launchd PATH)."""
    if explicit:
        p = str(Path(explicit).expanduser())
        return p if os.path.isfile(p) and os.access(p, os.X_OK) else shutil.which(explicit)
    found = shutil.which("agy")
    if found:
        return found
    for cand in (
        Path.home() / ".local" / "bin" / "agy",
        Path("/opt/homebrew/bin/agy"),
        Path("/usr/local/bin/agy"),
    ):
        if cand.is_file() and os.access(str(cand), os.X_OK):
            return str(cand)
    return None


def resolve_codex_bin(explicit: Optional[str] = None) -> Optional[str]:
    """Resolve `codex` executable (safe under minimal macOS launchd PATH)."""
    if explicit:
        p = str(Path(explicit).expanduser())
        return p if os.path.isfile(p) and os.access(p, os.X_OK) else shutil.which(explicit)
    found = shutil.which("codex")
    if found:
        return found
    for cand in (
        Path("/opt/homebrew/bin/codex"),
        Path("/usr/local/bin/codex"),
        Path.home() / ".local" / "bin" / "codex",
    ):
        if cand.is_file() and os.access(str(cand), os.X_OK):
            return str(cand)
    return None


def normalize_window_name(raw: str, window_minutes: Optional[int] = None) -> str:
    """Normalize window label strictly into '5h' | '周' | '月' (or short fallback)."""
    s = (raw or "").strip().lower()
    if s in ("5h", "session", "five hour", "five_hour", "5小时") or "5h" in s or "five hour" in s:
        return "5h"
    if s in ("周", "weekly", "week", "7d", "7天", "周额度", "周配额") or "week" in s:
        return "周"
    if s in ("月", "monthly", "month", "30d", "月度", "月额度") or "month" in s:
        return "月"
    if window_minutes is not None:
        if window_minutes <= 360:
            return "5h"
        if window_minutes <= 11520:
            return "周"
        return "月"
    return (raw or "5h")[:4]


def format_reset_in(remaining_secs: Optional[float]) -> str:
    """Format reset countdown strictly as 'xx后重置' (or '未激活' if window hasn't started)."""
    if remaining_secs is None:
        return "未激活"
    rem = max(0, int(round(remaining_secs)))
    if rem < 60:
        return "<1m后重置"
    mins_total = rem // 60
    if mins_total < 60:
        return f"{mins_total}m后重置"
    hours_total, mins = divmod(mins_total, 60)
    if hours_total < 24:
        return f"{hours_total}h{mins:02d}m后重置" if mins > 0 else f"{hours_total}h后重置"
    days, hours = divmod(hours_total, 24)
    if days >= 7 or hours == 0:
        return f"{days}天后重置"
    return f"{days}天{hours}h后重置"


def parse_timestamp_sec(val: Any) -> Optional[float]:
    """Parse Unix epoch (sec or ms) or ISO-8601 string into Unix seconds."""
    if val is None or val == "" or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        v = float(val)
        if not math.isfinite(v) or v <= 0:
            return None
        return v / 1000.0 if v > 1e11 else v
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            v = float(s)
            if not math.isfinite(v) or v <= 0:
                return None
            return v / 1000.0 if v > 1e11 else v
        except ValueError:
            pass
        try:
            iso = s[:-1] + "+00:00" if s.endswith("Z") else s
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def compute_window_record(
    *,
    name: str,
    used_pct: float,
    window_minutes: Optional[int] = None,
    resets_at: Any = None,
    time_pct: Optional[float] = None,
    reset_in: Optional[str] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Build a normalized quota window record with exact pace = used_pct / time_pct."""
    now = time.time() if now_ts is None else float(now_ts)
    used = max(0.0, min(100.0, float(used_pct)))
    win_label = normalize_window_name(name, window_minutes)

    if window_minutes is None:
        window_minutes = {"5h": 300, "周": 10080, "月": 43200}.get(win_label, 300)

    resets_ts = parse_timestamp_sec(resets_at)
    computed_time_pct: Optional[float] = None
    computed_reset_in: str

    if time_pct is not None:
        computed_time_pct = max(0.0, min(100.0, float(time_pct)))
        computed_reset_in = str(reset_in).strip() if reset_in else format_reset_in(
            (resets_ts - now) if resets_ts is not None else None
        )
    elif resets_ts is not None and window_minutes > 0:
        win_secs = float(window_minutes) * 60.0
        rem_secs = max(0.0, resets_ts - now)
        elapsed_secs = max(0.0, min(win_secs, win_secs - rem_secs))
        computed_time_pct = (elapsed_secs / win_secs) * 100.0
        computed_reset_in = str(reset_in).strip() if reset_in else format_reset_in(rem_secs)
    else:
        computed_time_pct = None
        computed_reset_in = str(reset_in).strip() if reset_in else "未激活"

    if used <= 0.0:
        pace = 0.0
    elif computed_time_pct is not None:
        pace = used / max(computed_time_pct, 2.0)
    else:
        pace = used / 100.0

    return {
        "name": win_label,
        "used_pct": round(used, 1),
        "time_pct": round(computed_time_pct, 1) if computed_time_pct is not None else None,
        "pace": round(pace, 2),
        "reset_in": computed_reset_in,
    }


# ── Direct Antigravity CLI (`agy usage --json`) ─────────────────────────────

def fetch_agy_usage_cli(
    agy_cmd: Optional[str] = None,
    *,
    timeout: float = 15.0,
) -> Optional[Dict[str, Any]]:
    """Query Antigravity quota directly via official `agy usage --json`."""
    exe = resolve_agy_bin(agy_cmd)
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "usage", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        doc = json.loads(proc.stdout)
        if not isinstance(doc, dict) or doc.get("status") != "SUCCESS":
            return None
        data = doc.get("command", {}).get("data")
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def parse_agy_usage_windows(
    agy_data: Dict[str, Any],
    *,
    group_name: str = "Gemini Models",
    now_ts: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Parse `agy usage --json` command.data into uniform 5h + 周 windows."""
    groups = agy_data.get("groups")
    if not isinstance(groups, list) or not groups:
        return []

    chosen = None
    for g in groups:
        if isinstance(g, dict) and str(g.get("name", "")).lower() == group_name.lower():
            chosen = g
            break
    if chosen is None:
        chosen = groups[0] if isinstance(groups[0], dict) else None
    if not chosen or not isinstance(chosen.get("buckets"), list):
        return []

    raw_buckets = [b for b in chosen["buckets"] if isinstance(b, dict)]
    order = {"5h": 0, "周": 1, "月": 2}
    raw_buckets.sort(
        key=lambda b: order.get(normalize_window_name(str(b.get("window") or b.get("name") or "")), 9)
    )

    out: List[Dict[str, Any]] = []
    for b in raw_buckets:
        if len(out) >= 2:
            break
        rem = b.get("remaining_fraction")
        if rem is None or isinstance(rem, bool):
            continue
        try:
            rem_f = float(rem)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(rem_f):
            continue
        used_pct = max(0.0, min(100.0, (1.0 - rem_f) * 100.0))
        win_raw = str(b.get("window") or b.get("name") or "")
        raw_mins = b.get("window_minutes") or b.get("windowDurationMins")
        win_mins: Optional[int] = None
        if raw_mins is not None and not isinstance(raw_mins, bool):
            try:
                m_int = int(raw_mins)
                if m_int > 0:
                    win_mins = m_int
            except (TypeError, ValueError):
                pass
        out.append(
            compute_window_record(
                name=win_raw,
                used_pct=used_pct,
                window_minutes=win_mins,
                resets_at=b.get("reset_time"),
                now_ts=now_ts,
            )
        )
    return out


# ── Direct Codex CLI (`codex app-server --stdio` JSON-RPC) ──────────────────

def _read_jsonrpc_response(
    proc: subprocess.Popen,
    expected_id: int,
    deadline: float,
) -> Optional[Dict[str, Any]]:
    """Read newline-delimited JSON-RPC messages from proc.stdout until `expected_id` or deadline."""
    stdout = proc.stdout
    if stdout is None:
        return None
    fd = stdout.fileno()
    buf = b""
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return None
        ready, _, _ = select.select([fd], [], [], min(rem, 0.5))
        if not ready:
            if proc.poll() is not None:
                return None
            continue
        chunk = os.read(fd, 65536)
        if not chunk:
            return None
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                msg = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and msg.get("id") == expected_id and ("result" in msg or "error" in msg):
                return msg


def fetch_codex_rate_limits_cli(
    codex_cmd: Optional[str] = None,
    *,
    timeout: float = 15.0,
) -> Optional[Dict[str, Any]]:
    """Query Codex rate limits directly via official `codex app-server --stdio` JSON-RPC."""
    exe = resolve_codex_bin(codex_cmd)
    if not exe:
        return None
    proc: Optional[subprocess.Popen] = None
    try:
        proc = subprocess.Popen(
            [exe, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        assert proc.stdin is not None
        deadline = time.monotonic() + timeout

        def _send(obj: Dict[str, Any]) -> None:
            proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
            proc.stdin.flush()

        _send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "moink-cli", "version": "0.3.0"}},
            }
        )
        init_resp = _read_jsonrpc_response(proc, 1, deadline)
        if not init_resp or "error" in init_resp:
            return None

        _send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        _send({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}})
        rl_resp = _read_jsonrpc_response(proc, 2, deadline)
        if not rl_resp or "error" in rl_resp:
            return None
        res = rl_resp.get("result")
        return res if isinstance(res, dict) else None
    except Exception:
        return None
    finally:
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            try:
                if proc.stdout:
                    proc.stdout.close()
            except OSError:
                pass


def parse_codex_rate_limits(
    codex_result: Dict[str, Any],
    *,
    limit_id: Optional[str] = None,
    now_ts: Optional[float] = None,
) -> tuple[List[Dict[str, Any]], str]:
    """Parse `account/rateLimits/read` result into (windows, plan_type)."""
    if not isinstance(codex_result, dict):
        return [], ""

    rl = None
    if limit_id and isinstance(codex_result.get("rateLimitsByLimitId"), dict):
        rl = codex_result["rateLimitsByLimitId"].get(limit_id)
    if not isinstance(rl, dict):
        rl = codex_result.get("rateLimits")
    if not isinstance(rl, dict):
        return [], ""

    plan_raw = str(rl.get("planType") or "").strip().upper()
    windows: List[Dict[str, Any]] = []
    for key in ("primary", "secondary"):
        slot = rl.get(key)
        if not isinstance(slot, dict) or slot.get("usedPercent") is None or isinstance(slot.get("usedPercent"), bool):
            continue
        try:
            used_f = float(slot["usedPercent"])
        except (TypeError, ValueError):
            continue
        if not math.isfinite(used_f):
            continue
        win_mins_raw = slot.get("windowDurationMins") or slot.get("windowMinutes")
        win_mins: Optional[int] = None
        if win_mins_raw is not None and not isinstance(win_mins_raw, bool):
            try:
                m_int = int(win_mins_raw)
                if m_int > 0:
                    win_mins = m_int
            except (TypeError, ValueError):
                pass
        windows.append(
            compute_window_record(
                name="",
                used_pct=used_f,
                window_minutes=win_mins,
                resets_at=slot.get("resetsAt"),
                now_ts=now_ts,
            )
        )
    return windows, plan_raw


# ── Custom / Company AI Plan Extensions ─────────────────────────────────────

def _parse_custom_account_json(
    raw: dict,
    *,
    default_name: str,
    default_plan: str,
    now_ts: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or default_name).strip()
    plan = str(raw.get("plan") or default_plan).strip()
    raw_wins = raw.get("windows")
    if not isinstance(raw_wins, list):
        return None
    wins: List[Dict[str, Any]] = []
    for w in raw_wins:
        if len(wins) >= 2:
            break
        if not isinstance(w, dict) or w.get("used_pct") is None or isinstance(w.get("used_pct"), bool):
            continue
        try:
            used_f = float(w["used_pct"])
            if not math.isfinite(used_f):
                continue
            wm_raw = w.get("window_minutes")
            wm_val: Optional[int] = None
            if wm_raw is not None and not isinstance(wm_raw, bool):
                wm_int = int(wm_raw)
                if wm_int > 0:
                    wm_val = wm_int
            tp_raw = w.get("time_pct")
            tp_val: Optional[float] = None
            if tp_raw is not None and not isinstance(tp_raw, bool):
                tp_f = float(tp_raw)
                if math.isfinite(tp_f):
                    tp_val = tp_f
        except (TypeError, ValueError):
            continue
        wins.append(
            compute_window_record(
                name=str(w.get("name") or "月"),
                used_pct=used_f,
                window_minutes=wm_val,
                resets_at=w.get("resets_at"),
                time_pct=tp_val,
                reset_in=w.get("reset_in"),
                now_ts=now_ts,
            )
        )
    if not wins:
        return None
    rec: Dict[str, Any] = {"name": name, "plan": plan, "windows": wins, "status": "ok"}
    raw_detail = raw.get("detail")
    if isinstance(raw_detail, dict):
        detail: Dict[str, str] = {}
        for k in ("tag", "left", "right", "compact"):
            v = str(raw_detail.get(k) or "").strip()
            if v:
                detail[k] = v
        if detail:
            rec["detail"] = detail
    return rec


def _fetch_command_account(
    command: str,
    *,
    default_name: str,
    default_plan: str,
    timeout: float = 10.0,
    now_ts: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    try:
        proc = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        raw = json.loads(proc.stdout.strip())
        return _parse_custom_account_json(
            raw, default_name=default_name, default_plan=default_plan, now_ts=now_ts
        )
    except Exception:
        return None


def _fetch_json_file_account(
    file_path: str,
    *,
    default_name: str,
    default_plan: str,
    now_ts: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    p = Path(file_path).expanduser()
    if not p.is_file():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return _parse_custom_account_json(
            raw, default_name=default_name, default_plan=default_plan, now_ts=now_ts
        )
    except Exception:
        return None


def collect_ai_quota(
    accounts_cfg: Optional[List[Dict[str, Any]]] = None,
    *,
    agy_cmd: Optional[str] = None,
    codex_cmd: Optional[str] = None,
    agy_usage_data: Optional[Dict[str, Any]] = None,
    codex_rate_limits: Optional[Dict[str, Any]] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Collect sanitized quota records directly from agy CLI, codex app-server, and custom extensions."""
    now = time.time() if now_ts is None else float(now_ts)
    cfgs = accounts_cfg if accounts_cfg is not None else [
        {"name": "Antigravity", "plan": "", "source": "agy", "bucket_group": "Gemini Models"},
        {"name": "Codex", "plan": "", "source": "codex"},
    ]

    agy_cache: Any = agy_usage_data if agy_usage_data is not None else _UNSET
    codex_cache: Any = codex_rate_limits if codex_rate_limits is not None else _UNSET
    results: List[Dict[str, Any]] = []

    for cfg in cfgs:
        if not isinstance(cfg, dict) or not cfg.get("enabled", True):
            continue
        src = str(cfg.get("source") or "").strip().lower()
        name = str(cfg.get("name") or "AI").strip()
        plan_override = str(cfg.get("plan") or "").strip()

        try:
            if src in ("agy", "agy_cli", "antigravity"):
                if agy_cache is _UNSET:
                    agy_cache = fetch_agy_usage_cli(agy_cmd)
                windows = (
                    parse_agy_usage_windows(
                        agy_cache,
                        group_name=str(cfg.get("bucket_group") or "Gemini Models"),
                        now_ts=now,
                    )
                    if isinstance(agy_cache, dict)
                    else []
                )
                if windows:
                    results.append({"name": name, "plan": plan_override, "windows": windows, "status": "ok"})
                elif cfg.get("show_unavailable", False):
                    results.append({"name": name, "plan": plan_override, "windows": [], "status": "unavailable"})

            elif src in ("codex", "codex_cli"):
                if codex_cache is _UNSET:
                    codex_cache = fetch_codex_rate_limits_cli(codex_cmd)
                windows, detected_plan = (
                    parse_codex_rate_limits(
                        codex_cache, limit_id=cfg.get("limit_id"), now_ts=now
                    )
                    if isinstance(codex_cache, dict)
                    else ([], "")
                )
                plan = plan_override or detected_plan
                if windows:
                    results.append({"name": name, "plan": plan, "windows": windows, "status": "ok"})
                elif cfg.get("show_unavailable", False):
                    results.append({"name": name, "plan": plan, "windows": [], "status": "unavailable"})

            elif src == "command":
                cmd = str(cfg.get("command") or "").strip()
                timeout = float(cfg.get("timeout", 10.0))
                rec = (
                    _fetch_command_account(
                        cmd, default_name=name, default_plan=plan_override, timeout=timeout, now_ts=now
                    )
                    if cmd
                    else None
                )
                if rec:
                    results.append(rec)
                elif cfg.get("show_unavailable", False):
                    results.append({"name": name, "plan": plan_override, "windows": [], "status": "unavailable"})

            elif src == "json_file":
                fp = str(cfg.get("path") or "").strip()
                rec = (
                    _fetch_json_file_account(fp, default_name=name, default_plan=plan_override, now_ts=now)
                    if fp
                    else None
                )
                if rec:
                    results.append(rec)
                elif cfg.get("show_unavailable", False):
                    results.append({"name": name, "plan": plan_override, "windows": [], "status": "unavailable"})

            elif src == "static":
                rec = _parse_custom_account_json(
                    cfg, default_name=name, default_plan=plan_override, now_ts=now
                )
                if rec:
                    results.append(rec)
                elif cfg.get("show_unavailable", False):
                    results.append({"name": name, "plan": plan_override, "windows": [], "status": "unavailable"})
        except Exception:
            if cfg.get("show_unavailable", False):
                results.append({"name": name, "plan": plan_override, "windows": [], "status": "unavailable"})

    return {
        "accounts": results,
        "updated_at": datetime.fromtimestamp(now).strftime("%H:%M"),
    }
