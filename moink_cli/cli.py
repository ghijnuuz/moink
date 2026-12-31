"""Command-line interface for MoInk macOS USB/BLE multi-page push, wallpaper, and device tools.

Six top-level command groups:
  moink push     Push configured carousel, a specific page, next page, or a local image
  moink page     Initialize config, list pages, preview 4-color output, inspect data, unpin
  moink service  Manage macOS launchd background push service (start / stop / status / logs)
  moink wp       Manage device-side idle wallpaper slots (up to 8 images)
  moink device   Device hardware status, USB/BLE scan, setup, ghosting clear, reboot
  moink doctor   One-shot environment, config, hardware, and service diagnostics
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .base_client import (
    MoinkBusyError,
    MoinkDeviceNotFoundError,
    MoinkTransportError,
    validate_wallpaper_slot,
)
from .ble_transport import create_moink_client, scan_ble_devices
from .carousel import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_STATE_PATH,
    collect_page_data,
    config_panel,
    init_office_config,
    load_config,
    load_state,
    merge_source_cache,
    parse_duration_seconds,
    render_configured_page,
    run_carousel_tick,
    save_state,
)
from .daemon import (
    DEFAULT_LOCK_FILE,
    get_service_status,
    push_image_once,
    push_instance_lock,
    read_service_logs,
    resolve_service_log_paths,
    start_service,
    stop_service,
)
from .doctor import run_doctor
from .protocol import (
    PANEL_A0,
    PANEL_A1,
    WP_MAX_SEC,
    WP_MAX_SLOTS,
    WP_MIN_SEC,
    encode_image_to_frame,
)
from .transport import list_usb_ports
from .ui_kit import make_eink_preview, prepare_arbitrary_image
from .wallpaper_index import (
    UNKNOWN_SLOT_NAME,
    get_wallpaper_index_record,
    reconcile_wallpaper_entries,
    record_wallpaper_add,
    record_wallpaper_clear,
    record_wallpaper_delete,
    wallpaper_device_key,
)

PRESET_MAP = {"default": 0, "line": 1, "board": 2, "0": 0, "1": 1, "2": 2}
PRESET_LABEL = {"0": "默认 (preset=0)", "1": "排线 (preset=1)", "2": "整合板 (preset=2)"}
HW_LABEL = {
    "fly": "飞线版 (hw=fly)",
    "fpc_old": "FPC 老排线 (hw=fpc_old)",
    "fpc_new": "FPC 新排线 (hw=fpc_new)",
    "fpc_dec": "FPC 12月改版 (hw=fpc_dec)",
    "board_old": "老整合板 (hw=board_old)",
    "board_new": "新整合板 (hw=board_new)",
}
PANEL_MAP = {"a0": PANEL_A0, "a1": PANEL_A1, "0": PANEL_A0, "1": PANEL_A1}


def _slot_arg(raw: str) -> int:
    try:
        val = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"壁纸槽号必须为整数 0..{WP_MAX_SLOTS - 1}: {raw!r}") from exc
    try:
        return validate_wallpaper_slot(val)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _add_conn_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--via",
        default=None,
        choices=["auto", "usb", "ble"],
        help="传输通道：auto=USB优先、无USB回退BLE（默认）；usb=仅USB；ble=仅BLE",
    )
    p.add_argument("--port", default=None, help="指定 USB 串口（自动锁定 USB 通道）")
    p.add_argument("--ble-addr", default=None, help="指定 BLE 设备地址/UUID（自动锁定 BLE）")
    p.add_argument("--ble-name", default=None, help="按 BLE 名称筛选，如 MoInk-A1B2（自动锁定 BLE）")


def _add_config_arg(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "-c",
        "--config",
        default=str(DEFAULT_CONFIG_PATH),
        help=f"轮播配置文件路径（默认 {DEFAULT_CONFIG_PATH}）",
    )


def _open_client(args: argparse.Namespace):
    return create_moink_client(
        via=args.via,
        port=args.port,
        ble_addr=args.ble_addr,
        ble_name=args.ble_name,
    )


def _estimate_lipo_pct(mv: int) -> int:
    if mv <= 3450:
        return 0
    if mv >= 4180:
        return 100
    return int(round((mv - 3450) * 100.0 / (4180 - 3450)))


def _fmt_duration(sec_str: str) -> str:
    try:
        v = int(sec_str)
    except ValueError:
        return sec_str
    if v == 0:
        return "关闭"
    if v % 86400 == 0:
        return f"{v // 86400} 天 ({v}s)"
    if v % 3600 == 0:
        return f"{v // 3600} 小时 ({v}s)"
    if v % 60 == 0:
        return f"{v // 60} 分钟 ({v}s)"
    return f"{v} 秒"


def _parse_duration_sec(raw: str, name: str) -> int:
    s = raw.strip().lower()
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
    if not s.isdigit():
        raise MoinkTransportError(f"{name} 格式非法: {raw!r}（支持如 off / 600 / 10m / 30m / 1h）")
    val = int(s) * mul
    if val != 0 and not (WP_MIN_SEC <= val <= WP_MAX_SEC):
        raise MoinkTransportError(f"{name} 超出范围：需为 0（关闭）或 {WP_MIN_SEC}..{WP_MAX_SEC} 秒")
    return val


def _path_vol_key(p: Path) -> Tuple[str, str]:
    parent_s = str(p.parent.resolve())
    name_s = p.name
    if sys.platform in ("darwin", "win32"):
        return (parent_s.casefold(), name_s.casefold())
    return (parent_s, name_s)


def _save_image_atomic(img, dest: Path) -> None:
    """Write preview PNG atomically via temp file + os.replace (never truncates target in place)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest.stem}.", suffix=dest.suffix or ".png", dir=str(dest.parent)
    )
    os.close(fd)
    try:
        img.save(tmp_name)
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _plan_preview_outputs(
    input_paths: List[str], save_preview: Optional[str]
) -> List[Optional[Path]]:
    """Resolve all preview output paths upfront and refuse any collision with source images."""
    if not save_preview:
        return [None] * len(input_paths)

    resolved_inputs = [Path(p).expanduser().resolve() for p in input_paths]
    preview_target = Path(save_preview).expanduser()
    if len(input_paths) > 1 and preview_target.exists() and not preview_target.is_dir():
        raise MoinkTransportError(f"批量上传时 --save-preview 必须指定目录，而不是已有文件: {preview_target}")

    is_dir_mode = len(input_paths) > 1 or preview_target.is_dir() or save_preview.endswith(("/", "\\"))
    planned: List[Optional[Path]] = []
    seen_out: set[Tuple[str, str]] = set()

    def _conflicts_with_inputs(cand: Path) -> bool:
        cand_res = cand.resolve()
        if cand_res in resolved_inputs:
            return True
        if cand.exists():
            for inp in resolved_inputs:
                try:
                    if os.path.samefile(cand, inp):
                        return True
                except OSError:
                    pass
        return False

    for idx, raw_p in enumerate(input_paths):
        src = Path(raw_p).expanduser()
        if is_dir_mode:
            candidate = preview_target / f"{src.stem}_eink.png"
            vk = _path_vol_key(candidate.resolve())
            if vk in seen_out:
                candidate = preview_target / f"{src.stem}_{idx + 1}_eink.png"
                vk = _path_vol_key(candidate.resolve())
        else:
            candidate = preview_target
            vk = _path_vol_key(candidate.resolve())

        if _conflicts_with_inputs(candidate):
            raise MoinkTransportError(f"预览输出路径与输入源文件冲突（拒绝写入以保护原图）: {candidate}")
        if vk in seen_out:
            raise MoinkTransportError(f"批量预览输出路径重复冲突: {candidate}")
        seen_out.add(vk)
        planned.append(candidate)

    return planned


def _display_mode_label(info: Dict[str, str]) -> str:
    if info.get("wp_act") == "1":
        return "壁纸态"
    if info.get("live") == "1":
        return "看板态"
    if "live" in info:
        return "待机/未知画面（开机后尚未推送看板）"
    return "看板态"


def _parse_strict_uint(info: Dict[str, str], field: str) -> int:
    raw = info.get(field)
    if raw is None or not raw.isascii() or not raw.isdigit():
        raise MoinkTransportError(f"设备状态字段 {field}={raw!r} 格式非法: {info.get('raw')}")
    return int(raw)


def _parse_wp_status_fields(info: Dict[str, str]) -> Tuple[int, int, int, int]:
    """Validate wallpaper status fields BEFORE reading or modifying local wallpaper index."""
    if "wp_cnt" not in info or "wp_idle" not in info:
        raise MoinkTransportError(
            "当前设备固件不支持空闲壁纸功能或返回状态缺少 wp_cnt/wp_idle，请先升级最新 moink_desk 固件。"
        )
    cnt = _parse_strict_uint(info, "wp_cnt")
    if not (0 <= cnt <= WP_MAX_SLOTS):
        raise MoinkTransportError(f"设备返回的壁纸数量越界 (wp_cnt={cnt}, 允许 0..{WP_MAX_SLOTS}): {info.get('raw')}")

    idle_s = _parse_strict_uint(info, "wp_idle")
    if idle_s != 0 and not (WP_MIN_SEC <= idle_s <= WP_MAX_SEC):
        raise MoinkTransportError(f"设备返回的空闲切图时长越界 (wp_idle={idle_s}): {info.get('raw')}")

    if "wp_rot" in info:
        rot_s = _parse_strict_uint(info, "wp_rot")
        if rot_s != 0 and not (WP_MIN_SEC <= rot_s <= WP_MAX_SEC):
            raise MoinkTransportError(f"设备返回的轮换时长越界 (wp_rot={rot_s}): {info.get('raw')}")
    else:
        rot_s = 1800

    if "wp_cur" in info:
        cur = _parse_strict_uint(info, "wp_cur")
        if (cnt == 0 and cur != 0) or (cnt > 0 and not (0 <= cur < cnt)):
            raise MoinkTransportError(f"设备返回的当前壁纸槽号越界 (wp_cur={cur}, wp_cnt={cnt}): {info.get('raw')}")
    else:
        cur = 0

    if "wp_act" in info and info["wp_act"] not in ("0", "1"):
        raise MoinkTransportError(f"设备返回的 wp_act={info['wp_act']!r} 非法: {info.get('raw')}")

    return cnt, cur, idle_s, rot_s


def _parse_ble_pin(raw: str) -> Optional[int]:
    s = raw.strip().lower()
    if s in ("off", "none", "clear", "a", "just_works"):
        return None
    if len(s) != 6 or not s.isdigit():
        raise MoinkTransportError("BLE 配对码必须是 6 位数字（如 482916），或传 off 切回模式 A")
    return int(s)


def _format_status_human(endpoint: Optional[str], info: Dict[str, str]) -> str:
    lines: List[str] = []
    dev_id = info.get("id")
    ep_s = f"{endpoint}" + (f" (ID: {dev_id})" if dev_id else "")
    lines.append(f"设备连接 : {ep_s}")

    ver = info.get("ver", "?")
    api = info.get("api", "?")
    panel = info.get("panel", "?")
    hw = info.get("hw")
    preset = info.get("preset", "?")
    if hw:
        hw_txt = HW_LABEL.get(hw, f"自定义 (hw={hw})")
    else:
        hw_txt = PRESET_LABEL.get(preset, f"自定义 (preset={preset})")
    vrot = "倒装 180°" if info.get("vrot") == "1" else "正装"
    lines.append(f"固件硬件 : {ver} (api={api}) · {panel} 屏 · {hw_txt} · {vrot}")

    try:
        bat_mv = int(info.get("bat_mv", "0"))
    except ValueError:
        bat_mv = 0
    usb_on = info.get("usb") == "1"
    if bat_mv > 0:
        pct = _estimate_lipo_pct(bat_mv)
        pwr = "USB 在线" if usb_on else "电池供电"
        warn = " [电量偏低]" if (bat_mv < 3550 and not usb_on) else ""
        lines.append(f"供电电量 : {bat_mv / 1000:.2f} V (约 {pct}% · {pwr}){warn}")
    else:
        lines.append(f"供电电量 : {'USB 在线' if usb_on else '未测得电池电压'}")

    disp = "刷屏中" if info.get("disp") == "1" else "空闲"
    disp_err = info.get("disp_err", "0")
    err_txt = "" if disp_err in ("", "0") else f" · 最近错误码 disp_err={disp_err}"
    heap = info.get("heap")
    heap_txt = f" · 剩余内存 {int(heap) / 1024:.1f} KB" if (heap and heap.isdigit()) else ""
    lines.append(f"屏幕状态 : {disp}{err_txt}{heap_txt}")

    sec = "模式 B (6 位 PIN)" if info.get("ble_sec") == "pin" else "模式 A (免码加密)"
    bonded = info.get("bonded", "0")
    mtu = info.get("mtu")
    mtu_txt = f" · 分片 {mtu} B" if mtu else ""
    lines.append(f"蓝牙安全 : {sec} · 已绑定 {bonded} 台{mtu_txt}")

    wp_cnt = info.get("wp_cnt", "0")
    wp_cur = info.get("wp_cur", "0")
    wp_act = _display_mode_label(info)
    wp_idle = _fmt_duration(info.get("wp_idle", "0"))
    wp_rot = _fmt_duration(info.get("wp_rot", "1800"))
    wp_policy = "自动切图关闭" if info.get("wp_idle", "0") == "0" else f"空闲 {wp_idle} 切换 · 轮换 {wp_rot}"
    lines.append(f"空闲壁纸 : {wp_cnt}/{WP_MAX_SLOTS} 张（当前 {wp_act} · 槽 #{wp_cur} · {wp_policy}）")

    if hw:
        if panel != "A1":
            lines.append("")
            lines.append("提示：若你使用的是 A1 屏，可运行一次：")
            lines.append("  moink device setup --panel A1")
    elif preset != "2" or panel != "A1":
        lines.append("")
        lines.append("提示：若你使用的是 V1.0 整合板 + A1 屏，可运行一次：")
        lines.append("  moink device setup --preset board --panel A1 --reboot")
    return "\n".join(lines)


# ── 1. `moink push` ──────────────────────────────────────────────────────────

def _push_local_image(args: argparse.Namespace, img_path: str) -> int:
    if args.pin:
        raise ValueError("推送本地图片不支持 --pin 参数")
    panel_id = PANEL_MAP[(args.panel or "A1").lower()]
    preview_out = _plan_preview_outputs([img_path], args.save_preview)[0]
    img, eff_dither = prepare_arbitrary_image(
        img_path,
        portrait=not args.landscape,
        fit=args.fit,
        dither=args.dither,
    )
    if preview_out is not None:
        prev = make_eink_preview(img)
        _save_image_atomic(prev, preview_out)
        print(f"预览已保存 -> {preview_out}")
    if args.dry_run:
        frame = encode_image_to_frame(img, dither=eff_dither, panel=panel_id)
        print(f"dry-run 完成，帧大小 {len(frame)} B")
        return 0

    try:
        res = push_image_once(
            img,
            via=args.via,
            port=args.port,
            ble_addr=args.ble_addr,
            ble_name=args.ble_name,
            dither=eff_dither,
            panel=panel_id,
            skip_unchanged=False,
            force=True,
            wait_done=args.wait,
            lock_file=DEFAULT_LOCK_FILE,
        )
    except (MoinkDeviceNotFoundError, MoinkBusyError) as exc:
        if args.quiet_offline:
            print(f"[{time.strftime('%H:%M:%S')}] skipped: {exc}")
            return 0
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    print(f"已推送图片 ({res.get('endpoint')}): {res['bytes']} B (sha256={res['sha256'][:12]})")
    return 0


def _cmd_push(args: argparse.Namespace) -> int:
    targets: List[str] = list(args.target or [])
    if len(targets) > 2:
        raise ValueError("用法: moink push [next | <page_id> | image <图片路径>]")

    if targets and targets[0] == "image":
        if len(targets) != 2:
            raise ValueError("用法: moink push image <图片路径>")
        return _push_local_image(args, targets[1])

    if len(targets) == 2:
        raise ValueError(f"无法识别的推送目标: {' '.join(targets)}（推图片请用 `moink push image <路径>`）")

    advance = False
    target_page: Optional[str] = None
    pin_sec: Optional[int] = None

    if len(targets) == 1:
        if targets[0] == "next":
            if args.pin:
                raise ValueError("`moink push next` 不支持 --pin，请指定具体页面 ID，如 `moink push ai --pin 30m`")
            advance = True
        else:
            target_page = targets[0]
            if args.pin:
                pin_sec = parse_duration_seconds(args.pin, default=0)
                if pin_sec <= 0:
                    raise ValueError("固定时长 --pin 必须大于 0（取消固定请用 `moink page unpin`）")
    elif args.pin:
        raise ValueError("使用 --pin 时请指定页面 ID，如 `moink push ai --pin 30m`")

    cfg_path = Path(args.config).expanduser()
    panel_id = PANEL_MAP[args.panel.lower()] if args.panel else None
    try:
        res = run_carousel_tick(
            cfg_path,
            via=args.via,
            port=args.port,
            ble_addr=args.ble_addr,
            ble_name=args.ble_name,
            panel_override=panel_id,
            advance=advance,
            target_page_id=target_page,
            pin_sec=pin_sec,
            force_push=args.force,
            force_refresh=args.refresh,
            keepalive=args.keepalive,
            wait_done=args.wait,
            dry_run=args.dry_run,
        )
    except (MoinkDeviceNotFoundError, MoinkBusyError) as exc:
        if args.quiet_offline:
            print(f"[{time.strftime('%H:%M:%S')}] skipped: {exc}")
            return 0
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    ep = f", via={res['endpoint']}" if res.get("endpoint") else ""
    page_s = f" [{res.get('page_id')}]" if res.get("page_id") else ""
    pin_s = f" (固定 {args.pin})" if (target_page and args.pin) else ""
    sha_s = f" (sha256={res['sha256'][:12]})" if res.get("sha256") else ""
    print(f"结果: {res['action']}{page_s}{pin_s}{ep}{sha_s}")
    return 0


# ── 2. `moink page` ──────────────────────────────────────────────────────────

def _cmd_page_init(args: argparse.Namespace) -> int:
    cfg_p, script_p = init_office_config(
        Path(args.config).expanduser(),
        city=args.city,
        force=args.force,
    )
    print(f"已生成轮播配置 -> {cfg_p}")
    print(f"已生成公司 AI Plan 扩展脚本示例 -> {script_p}")
    print("\n下一步：")
    print("  1) 离线预览页面 : moink page preview")
    print("  2) 立即推送上屏 : moink push --wait")
    print("  3) 启动后台轮播 : moink service start")
    return 0


def _cmd_page_ls(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser()
    cfg = load_config(cfg_path)
    state = load_state(DEFAULT_STATE_PATH)
    pages = [p for p in cfg.get("pages", []) if isinstance(p, dict)]
    cur_idx = int(state.get("current_index", 0)) % max(1, len(pages))
    pinned = state.get("pinned_page")
    pin_until = float(state.get("pin_until_ts", 0.0) or 0.0)
    now = time.time()
    pin_active = bool(pinned and pin_until > now)
    sched = cfg.get("schedule") if isinstance(cfg.get("schedule"), dict) else {}

    rows = []
    for idx, p in enumerate(pages):
        pid = str(p.get("id") or f"page_{idx}")
        rows.append(
            {
                "index": idx,
                "id": pid,
                "template": str(p.get("template") or ""),
                "duration": str(p.get("duration") or sched.get("default_duration") or "10m"),
                "current": idx == cur_idx,
                "pinned": pin_active and str(pinned) == pid,
            }
        )
    if args.json:
        print(json.dumps({"config": str(cfg_path), "schedule": sched, "pages": rows}, indent=2, ensure_ascii=False))
        return 0

    print(f"轮播配置 : {cfg_path}")
    print(f"轮播节奏 : tick={sched.get('tick_interval', '5m')} · 默认停留={sched.get('default_duration', '10m')}")
    for r in rows:
        mark = "*" if r["current"] else " "
        rem_sec = max(0.0, pin_until - now)
        rem_lbl = "<1m" if rem_sec < 60 else f"{int(rem_sec // 60)}m"
        pin_s = f" [固定剩余 {rem_lbl}]" if r["pinned"] else ""
        print(f"  {mark} {r['id']:<14} template={r['template']:<18} duration={r['duration']}{pin_s}")
    return 0


def _cmd_page_preview(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser()
    cfg = load_config(cfg_path)
    panel_id = config_panel(cfg)
    state = load_state(DEFAULT_STATE_PATH)
    out_dir = Path(args.out_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)

    pages = [p for p in cfg.get("pages", []) if isinstance(p, dict)]
    if args.page_id and not args.all:
        pages = [p for p in pages if str(p.get("id")) == args.page_id]
        if not pages:
            avail = ", ".join(str(p.get("id")) for p in cfg.get("pages", []))
            raise ValueError(f"未找到页面 {args.page_id!r}，可用页面: {avail}")

    now_ts = time.time()
    for idx, p_cfg in enumerate(pages):
        pid = str(p_cfg.get("id") or f"page_{idx}")
        safe_pid = re.sub(r"[^A-Za-z0-9._-]+", "_", pid).strip("._") or f"page_{idx}"
        img = render_configured_page(
            cfg, p_cfg, state, now_ts=now_ts, force_refresh=args.refresh
        )
        eink = make_eink_preview(img)
        raw_path = out_dir / f"preview_{safe_pid}_raw.png"
        sim_path = out_dir / f"preview_{safe_pid}_eink.png"
        img.save(raw_path)
        eink.save(sim_path)
        print(f"[{pid}] 纯四色图  -> {raw_path}")
        print(f"[{pid}] 墨水屏模拟 -> {sim_path}")
        if args.save_bin:
            frame = encode_image_to_frame(img, dither="none", panel=panel_id)
            bin_path = out_dir / f"preview_{safe_pid}.bin"
            bin_path.write_bytes(frame)
            print(f"[{pid}] 2bpp 帧   -> {bin_path} ({len(frame)} B)")
    try:
        merge_source_cache(state, DEFAULT_STATE_PATH)
    except OSError:
        pass
    return 0


def _cmd_page_inspect(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser()
    cfg = load_config(cfg_path)
    state = load_state(DEFAULT_STATE_PATH)
    pages = [p for p in cfg.get("pages", []) if isinstance(p, dict)]
    matched = next((p for p in pages if str(p.get("id")) == args.page_id), None)
    if matched is None:
        avail = ", ".join(str(p.get("id")) for p in pages)
        raise ValueError(f"未找到页面 {args.page_id!r}，可用页面: {avail}")

    tpl, payload, opts = collect_page_data(
        cfg, matched, state, now_ts=time.time(), force_refresh=args.refresh
    )
    try:
        merge_source_cache(state, DEFAULT_STATE_PATH)
    except OSError:
        pass
    print(
        json.dumps(
            {"id": args.page_id, "template": tpl, "options": opts, "data": payload},
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def _cmd_page_unpin(_args: argparse.Namespace) -> int:
    with push_instance_lock(DEFAULT_LOCK_FILE):
        state = load_state(DEFAULT_STATE_PATH)
        had = bool(state.pop("pinned_page", None))
        state.pop("pin_until_ts", None)
        save_state(state, DEFAULT_STATE_PATH)
    print("已取消固定，恢复自动轮播。" if had else "当前未固定任何页面。")
    return 0


# ── 3. `moink service` ───────────────────────────────────────────────────────

def _cmd_service_start(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser()
    cfg = load_config(cfg_path)
    sched = cfg.get("schedule") if isinstance(cfg.get("schedule"), dict) else {}
    raw_interval = args.interval if args.interval is not None else sched.get("tick_interval")
    interval_s = parse_duration_seconds(raw_interval, default=300)
    if interval_s < 30:
        raise ValueError(f"后台服务唤醒间隔不能小于 30 秒: {raw_interval!r}（停止服务请用 `moink service stop`）")
    via = args.via or ("usb" if args.port else ("ble" if (args.ble_addr or args.ble_name) else "auto"))
    plist = start_service(
        config_path=str(cfg_path),
        interval_s=interval_s,
        via=via,
        port=args.port,
        ble_addr=args.ble_addr,
        ble_name=args.ble_name,
        keepalive=not args.no_keepalive,
    )
    print(f"已启动 macOS 后台定时推送服务: {plist}")
    print(f"配置文件: {cfg_path} | 传输通道: {via} | 唤醒周期: {_fmt_duration(str(interval_s))}")
    if via in ("auto", "ble"):
        print("提示：若首次走 BLE，建议先在前台跑一次 `moink device scan` 允许 macOS 蓝牙权限。")
    print("查看日志: moink service logs")
    return 0


def _cmd_service_stop(_args: argparse.Namespace) -> int:
    removed = stop_service()
    print("已停止并卸载后台定时推送服务。" if removed else "当前未安装后台定时推送服务。")
    return 0


def _cmd_service_status(args: argparse.Namespace) -> int:
    st = get_service_status()
    if args.json:
        print(json.dumps(st, indent=2, ensure_ascii=False))
        return 0
    if not st.get("installed"):
        if st.get("legacy_plist"):
            print(f"后台服务 : 未启动新版服务，但存在旧版遗留配置 ({st['legacy_plist']})")
            print("           运行 `moink service start` 自动清理旧服务并启动新版，或 `moink service stop` 卸载")
            return 0
        print("后台服务 : 未启动（运行 `moink service start` 安装并启动）")
        return 0
    if st.get("corrupt"):
        print(f"后台服务 : plist 损坏 ({st.get('plist')}): {st.get('error')}")
        return 1
    loaded = st.get("loaded")
    state_s = "运行中" if loaded is True else ("未加载" if loaded is False else f"未知 ({st.get('load_error') or ''})")
    print(f"后台服务 : {state_s}")
    if st.get("legacy_args"):
        print("兼容警告 : 检测到旧版后台服务参数，请重新执行 `moink service start` 升级配置")
    print(f"唤醒周期 : {_fmt_duration(str(st.get('interval_s', 0)))}")
    print(f"Plist    : {st.get('plist')}")
    print(f"日志文件 : {st.get('log_out')}")
    if st.get("recent_log"):
        print(f"最近输出 : {st['recent_log'][-1]}")
    if st.get("recent_err"):
        print(f"最近错误 : {st['recent_err'][-1]}")
    return 0


def _cmd_service_logs(args: argparse.Namespace) -> int:
    out_log, err_log = resolve_service_log_paths()
    target = err_log if args.err else out_log
    n_lines = max(1, int(args.lines))
    if args.follow:
        if not target.exists():
            print(f"日志文件尚不存在: {target}")
            return 0
        try:
            return subprocess.call(["tail", "-n", str(n_lines), "-f", str(target)])
        except KeyboardInterrupt:
            return 0

    path, lines = read_service_logs(err=args.err, lines=n_lines)
    if not lines:
        print(f"暂无日志 ({path})")
        return 0
    for ln in lines:
        print(ln)
    return 0


# ── 4. `moink wp` ────────────────────────────────────────────────────────────

def _cmd_wp_ls(args: argparse.Namespace) -> int:
    with push_instance_lock(DEFAULT_LOCK_FILE):
        with _open_client(args) as cli:
            info = cli.ping()
            ep = cli.port
            dev_id = cli.device_id
        cnt, cur, idle_val, rot_val = _parse_wp_status_fields(info)
        act = info.get("wp_act") == "1"
        wp_key = wallpaper_device_key(device_id=dev_id, endpoint=ep)
        entries, index_synced, persist_ok = reconcile_wallpaper_entries(wp_key, cnt)

    rows = []
    for idx in range(cnt):
        meta = entries[idx] if idx < len(entries) else {}
        rows.append(
            {
                "slot": idx,
                "current": idx == cur,
                "active": act and idx == cur,
                "name": str(meta.get("name") or UNKNOWN_SLOT_NAME),
                "source": str(meta.get("source", "")),
                "orientation": str(meta.get("orientation", "")),
                "dither": str(meta.get("dither", "")),
                "added_at": str(meta.get("added_at", "")),
            }
        )

    if not persist_ok:
        print("警告：本地壁纸索引写盘失败，请检查 ~/.cache/moink 权限。", file=sys.stderr)

    if args.json:
        print(
            json.dumps(
                {
                    "endpoint": ep,
                    "device_id": dev_id,
                    "wp_cnt": cnt,
                    "wp_cur": cur,
                    "wp_act": act,
                    "wp_idle": idle_val,
                    "wp_rot": rot_val,
                    "index_synced": index_synced,
                    "slots": rows,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    idle_s = _fmt_duration(str(idle_val))
    rot_s = _fmt_duration(str(rot_val))
    print(f"设备壁纸库 ({ep} · {cnt}/{WP_MAX_SLOTS} 张 · 当前 {_display_mode_label(info)} · 空闲切图={idle_s} · 轮换={rot_s})")
    if cnt == 0:
        print("  （壁纸库为空，使用 `moink wp add <图片...>` 上传）")
        return 0
    for r in rows:
        mark = "*" if r["active"] else (">" if r["current"] else " ")
        extra = " · ".join(x for x in (r["orientation"], r["dither"], r["added_at"]) if x)
        extra_s = f"  [{extra}]" if extra else ""
        print(f"  {mark} #{r['slot']}  {r['name']}{extra_s}")
    if not index_synced:
        print("提示：本机壁纸文件名索引与设备端状态不一致，已隐藏不可靠文件名以防误删。")
    if act:
        print("说明：* 表示当前屏幕正在显示的壁纸槽。")
    else:
        print(f"说明：> 表示下次切壁纸或双击按键的参考槽位（当前处于{_display_mode_label(info)}）。")
    return 0


def _cmd_wp_add(args: argparse.Namespace) -> int:
    paths: List[str] = list(args.paths)
    orientation = "landscape" if args.landscape else "portrait"
    panel_id = PANEL_MAP[args.panel.lower()]

    preview_outputs = _plan_preview_outputs(paths, args.save_preview)

    prepared: List[Tuple[str, bytes, Optional[Path], Optional[object]]] = []
    for p, out_prev in zip(paths, preview_outputs):
        img, eff_dither = prepare_arbitrary_image(
            p,
            portrait=not args.landscape,
            fit=args.fit,
            dither=args.dither,
        )
        prev_img = make_eink_preview(img) if out_prev is not None else None
        frame = encode_image_to_frame(img, dither=eff_dither, panel=panel_id)
        prepared.append((p, frame, out_prev, prev_img))

    for _p, _frame, out_prev, prev_img in prepared:
        if out_prev is not None and prev_img is not None:
            _save_image_atomic(prev_img, out_prev)
            print(f"壁纸模拟预览已保存 -> {out_prev}")

    if args.dry_run:
        print(f"dry-run 完成：共转换 {len(prepared)} 张壁纸（每张 {len(prepared[0][1])} B）")
        return 0

    uploaded = 0
    with push_instance_lock(DEFAULT_LOCK_FILE), _open_client(args) as cli:
        status = cli.ensure_wallpaper_support()
        prev_cnt, _cur, _idle_s, _rot_s = _parse_wp_status_fields(status)
        dev_id = cli.device_id
        ep = cli.port
        wp_key = wallpaper_device_key(device_id=dev_id, endpoint=ep)

        for idx, (src_path, frame, _out_prev, _prev_img) in enumerate(prepared):
            is_last = idx == len(prepared) - 1
            show_now = bool(args.show and is_last)
            wait_now = bool(args.wait and show_now)
            try:
                rep = cli.save_wallpaper(frame, show=show_now, wait_done=False)
            except MoinkTransportError as exc:
                if uploaded > 0:
                    raise MoinkTransportError(
                        f"已成功存入 {uploaded}/{len(prepared)} 张；上传 {Path(src_path).name} 时失败: {exc}"
                    ) from exc
                raise

            slot_int = int(rep["slot"])
            wp_cnt_int = int(rep["wp_cnt"])
            actual_shown = rep.get("show") == "1"
            index_ok = record_wallpaper_add(
                wp_key,
                slot_int,
                wp_cnt=wp_cnt_int,
                expected_prev_cnt=prev_cnt,
                source_path=src_path,
                orientation=orientation,
                fit=args.fit,
                dither=args.dither,
            )
            prev_cnt = wp_cnt_int
            uploaded += 1
            action_s = (
                "已触发立即显示"
                if actual_shown
                else ("保存成功（未立即显示）" if show_now else "静默保存")
            )
            idx_note = "" if index_ok else "，警告：本地索引写入失败"
            print(
                f"已存入壁纸槽 #{slot_int} <- {Path(src_path).name} "
                f"({ep}, 共 {wp_cnt_int}/{WP_MAX_SLOTS} 张, {action_s}{idx_note})"
            )

            if show_now and not actual_shown:
                idx_state = "本地索引已更新" if index_ok else "本地索引写入失败"
                raise MoinkTransportError(
                    f"壁纸已存入槽 #{slot_int}（{idx_state}），但设备未能立即显示（可能正在关机/重启）。"
                )

            if wait_now:
                try:
                    cli.wait_display_idle()
                except MoinkTransportError as exc:
                    idx_state = "本地索引已更新" if index_ok else "本地索引写入失败"
                    raise MoinkTransportError(
                        f"壁纸已存入槽 #{slot_int}（{idx_state}），但刷屏显示失败: {exc}"
                    ) from exc
    return 0


def _apply_wp_config(
    args: argparse.Namespace, *, idle_s: Optional[int], rot_s: Optional[int]
) -> Tuple[Optional[str], Dict[str, str]]:
    with push_instance_lock(DEFAULT_LOCK_FILE), _open_client(args) as cli:
        rep = cli.configure_wallpaper(idle_s=idle_s, rotate_s=rot_s)
        return cli.port, rep


def _cmd_wp_config(args: argparse.Namespace) -> int:
    if args.idle is None and args.rotate is None:
        raise MoinkTransportError("请至少指定 --idle 或 --rotate（如 --idle 10m --rotate 30m）")
    idle_s = _parse_duration_sec(args.idle, "--idle") if args.idle is not None else None
    rot_s = _parse_duration_sec(args.rotate, "--rotate") if args.rotate is not None else None
    ep, rep = _apply_wp_config(args, idle_s=idle_s, rot_s=rot_s)
    print(
        f"已保存壁纸策略 ({ep}): 空闲切图={_fmt_duration(rep.get('wp_idle', '0'))}, "
        f"定时轮换={_fmt_duration(rep.get('wp_rot', '1800'))}, "
        f"已存壁纸={rep.get('wp_cnt', '0')}/{WP_MAX_SLOTS}"
    )
    return 0


def _cmd_wp_on(args: argparse.Namespace) -> int:
    idle_s = _parse_duration_sec(args.idle, "idle")
    if idle_s == 0:
        raise MoinkTransportError("开启空闲壁纸请传入至少 30 秒的时长（如 `moink wp on 10m`），关闭请用 `moink wp off`")
    rot_s = _parse_duration_sec(args.rotate, "--rotate") if args.rotate is not None else None
    ep, rep = _apply_wp_config(args, idle_s=idle_s, rot_s=rot_s)
    print(
        f"已开启空闲自动壁纸 ({ep}): 空闲切图={_fmt_duration(rep.get('wp_idle', str(idle_s)))}, "
        f"定时轮换={_fmt_duration(rep.get('wp_rot', '1800'))}, "
        f"已存壁纸={rep.get('wp_cnt', '0')}/{WP_MAX_SLOTS}"
    )
    if rep.get("wp_cnt") == "0":
        print("提示：设备壁纸库目前为空，请执行 `moink wp add <图片...>` 上传至少一张壁纸。")
    return 0


def _cmd_wp_off(args: argparse.Namespace) -> int:
    ep, rep = _apply_wp_config(args, idle_s=0, rot_s=None)
    print(f"已关闭空闲自动壁纸 ({ep}, 已存壁纸 {rep.get('wp_cnt', '0')}/{WP_MAX_SLOTS} 张仍保留，可双击按键手动切换)。")
    return 0


def _cmd_wp_show(args: argparse.Namespace) -> int:
    if args.slot is not None:
        validate_wallpaper_slot(args.slot)
    with push_instance_lock(DEFAULT_LOCK_FILE), _open_client(args) as cli:
        rep = cli.show_wallpaper(slot=args.slot, wait_done=args.wait)
        ep = cli.port
    print(f"已切换到壁纸槽 #{rep.get('slot', '?')} ({ep}, 共 {rep.get('wp_cnt', '?')} 张)")
    return 0


def _cmd_wp_rm(args: argparse.Namespace) -> int:
    slot = validate_wallpaper_slot(args.slot)
    with push_instance_lock(DEFAULT_LOCK_FILE):
        with _open_client(args) as cli:
            status = cli.ping()
            prev_cnt, _cur, _idle_s, _rot_s = _parse_wp_status_fields(status)
            dev_id = cli.device_id
            ep = cli.port
            wp_key = wallpaper_device_key(device_id=dev_id, endpoint=ep)

            prior_rec = get_wallpaper_index_record(wp_key)
            prior_entries = prior_rec.get("entries", []) if isinstance(prior_rec, dict) else []
            prior_had_named = bool(
                isinstance(prior_entries, list)
                and any(isinstance(e, dict) and not e.get("unknown") for e in prior_entries)
            )
            entries_now, _is_synced, persist_ok = reconcile_wallpaper_entries(wp_key, prev_cnt)
            now_has_named = any(isinstance(e, dict) and not e.get("unknown") for e in entries_now)
            if prior_had_named and not now_has_named:
                warn_io = "（警告：失效标记写盘失败）" if not persist_ok else ""
                raise MoinkTransportError(
                    f"设备壁纸数量与本地记录不一致，文件名已过期{warn_io}；已取消删除以防误删！请先运行 `moink wp ls` 确认后再删。"
                )

            rep = cli.delete_wallpaper(slot)
        wp_cnt_val = int(rep["wp_cnt"]) if rep.get("wp_cnt", "").isdigit() else None
        index_ok = record_wallpaper_delete(wp_key, slot, wp_cnt=wp_cnt_val)
    idx_note = "" if index_ok else "，警告：本地索引写入失败"
    print(f"已删除壁纸槽 #{rep.get('deleted', slot)} ({ep}, 剩余 {rep.get('wp_cnt', '?')}/{WP_MAX_SLOTS} 张{idx_note})")
    return 0


def _cmd_wp_clear(args: argparse.Namespace) -> int:
    with push_instance_lock(DEFAULT_LOCK_FILE):
        with _open_client(args) as cli:
            if not cli.device_id:
                try:
                    cli.ping()
                except Exception:
                    pass
            dev_id = cli.device_id
            cli.clear_wallpapers()
            ep = cli.port
        wp_key = wallpaper_device_key(device_id=dev_id, endpoint=ep)
        index_ok = record_wallpaper_clear(wp_key)
    idx_note = "" if index_ok else "（警告：本地索引写入失败）"
    print(f"已清空设备端壁纸库 ({ep}){idx_note}。")
    return 0


# ── 5. `moink device` ────────────────────────────────────────────────────────

def _cmd_device_status(args: argparse.Namespace) -> int:
    with push_instance_lock(DEFAULT_LOCK_FILE), _open_client(args) as cli:
        info = cli.ping()
        ep = cli.port
        dev_id = cli.device_id
    if args.json:
        print(json.dumps({"endpoint": ep, "device_id": dev_id, "info": info}, indent=2, ensure_ascii=False))
        return 0
    print(_format_status_human(ep, info))
    return 0


def _cmd_device_scan(args: argparse.Namespace) -> int:
    print("== USB 串口 ==")
    usb_hits = [p for p in list_usb_ports() if p.vid is not None]
    if usb_hits:
        for p in usb_hits:
            mark = "  <-- ESP32-C3 (MoInk)" if p.vid == 0x303A else ""
            print(f"  {p.device:<34} VID=0x{p.vid:04X} PID=0x{p.pid:04X}{mark}")
    else:
        print("  （无已连接的 USB 串口）")

    print(f"\n== BLE 蓝牙设备（扫描 {args.timeout:.1f}s）==")
    devs = scan_ble_devices(timeout=args.timeout, name_filter=args.ble_name)
    if devs:
        for d in devs:
            print(f"  {d.name:<18} RSSI={d.rssi:>4} dBm   {d.address}")
    else:
        print("  （未发现 MoInk BLE 设备）")
    return 0


def _cmd_device_setup(args: argparse.Namespace) -> int:
    has_hw_cfg = any(x is not None for x in (args.panel, args.preset, args.vrot))
    panel = PANEL_MAP[args.panel.lower()] if args.panel else None
    preset = PRESET_MAP[args.preset.lower()] if args.preset else None
    vrot = args.vrot

    with push_instance_lock(DEFAULT_LOCK_FILE), _open_client(args) as cli:
        reboot_needed = False
        if has_hw_cfg or (args.ble_pin is None and not args.ble_unpair):
            rep = cli.configure(
                panel=panel,
                vrot=vrot,
                preset=preset,
                mark_setup_done=not args.no_mark_done,
            )
            print(f"已写入配置 ({cli.port}):", rep.get("raw"))
            reboot_needed = rep.get("reboot_needed") == "1"

        if args.ble_pin is not None:
            pin_val = _parse_ble_pin(args.ble_pin)
            rep_b = cli.set_ble_pin(pin_val)
            mode_desc = f"模式 B (6 位 PIN {pin_val:06d})" if pin_val is not None else "模式 A (免码加密配对)"
            if rep_b.get("pending") == "1":
                print(f"已受理 BLE 安全切换 -> {mode_desc}（约 250 ms 后断开并清空旧绑定）:", rep_b.get("raw"))
            else:
                print(f"已切换 BLE 安全 -> {mode_desc}:", rep_b.get("raw"))
            print("提示：若本机之前配对过，请在 macOS 系统设置 → 蓝牙中先「忽略此设备」，再重新连接配对。")
        elif args.ble_unpair:
            rep_u = cli.ble_unpair()
            if rep_u.get("pending") == "1":
                print("已受理设备端 BLE 解绑（约 250 ms 后断开并清空绑定）:", rep_u.get("raw"))
            else:
                print("已清除设备端 BLE 绑定（可配对新 Mac）:", rep_u.get("raw"))

        if args.reboot or reboot_needed:
            print("正在安全软重启（保持 GPIO2 自锁，不掉电）…")
            rep_r = cli.reboot()
            print("重启响应:", rep_r.get("raw"))
    return 0


def _cmd_device_clear(args: argparse.Namespace) -> int:
    with push_instance_lock(DEFAULT_LOCK_FILE), _open_client(args) as cli:
        rep = cli.clear_ghosting(cycles=args.cycles)
        ep = cli.port
        print(f"清残影已触发 ({ep}):", rep.get("raw"))
        if args.wait:
            cli.wait_display_idle(timeout=90.0)
            print("清残影完成。")
    return 0


def _cmd_device_reboot(args: argparse.Namespace) -> int:
    with push_instance_lock(DEFAULT_LOCK_FILE), _open_client(args) as cli:
        rep = cli.reboot()
        print(f"重启响应 ({cli.port}):", rep.get("raw"))
    return 0


# ── 6. `moink doctor` ────────────────────────────────────────────────────────

def _cmd_doctor(args: argparse.Namespace) -> int:
    checks = run_doctor(
        offline=args.offline,
        scan_ble=not args.no_ble,
        ble_timeout=args.timeout,
        via=args.via,
        port=args.port,
        ble_addr=args.ble_addr,
        ble_name=args.ble_name,
        config_path=Path(args.config).expanduser(),
    )
    has_fail = any(c.status == "fail" for c in checks)
    if args.json:
        print(json.dumps({"ok": not has_fail, "checks": [c.to_dict() for c in checks]}, indent=2, ensure_ascii=False))
        return 1 if has_fail else 0

    icons = {"ok": "✅", "warn": "⚠️", "fail": "❌"}
    print("== MoInk 自检报告 ==")
    for c in checks:
        print(f"{icons.get(c.status, '?')} [{c.name}] {c.summary}")
        if c.hint:
            print(f"   → {c.hint}")
    return 1 if has_fail else 0


# ── Parser Construction ──────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="moink",
        description="MoInk 3.98 寸四色墨水屏多内容推图、壁纸与设备管理工具",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    # 1) push
    p_push = sub.add_parser(
        "push",
        help="推内容上屏：轮播推图 / 指定页 / next / image <图片>",
        description=(
            "用法示例:\n"
            "  moink push                     按配置轮播推送一次\n"
            "  moink push next                立即切到下一页并推送\n"
            "  moink push ai --pin 30m        立即推送指定页（可选固定时长）\n"
            "  moink push image photo.jpg     推送任意本地图片"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_push.add_argument("target", nargs="*", help="省略=按配置轮播；next=下一页；<page_id>=指定页；image <文件>=推图片")
    _add_config_arg(p_push)
    _add_conn_args(p_push)
    p_push.add_argument("--panel", default=None, choices=["A0", "A1", "a0", "a1"])
    p_push.add_argument("--pin", default=None, help="配合指定页使用，临时固定时长（如 30m / 2h）")
    p_push.add_argument("--force", action="store_true", help="强制刷屏（忽略设备帧摘要去重）")
    p_push.add_argument("--refresh", action="store_true", help="忽略本地源缓存，强制重新拉取数据")
    p_push.add_argument("--keepalive", action="store_true", default=True, help="无变化跳过刷屏时发轻量 PING 续期（默认开启）")
    p_push.add_argument("--no-keepalive", action="store_false", dest="keepalive", help="关闭无变化 PING 续期")
    p_push.add_argument("--wait", action="store_true", help="等待物理刷屏完成")
    p_push.add_argument("--dry-run", action="store_true", help="仅渲染打包，不发往设备")
    p_push.add_argument("--quiet-offline", action="store_true", help="设备离线或忙时以退出码 0 退出（供后台服务）")
    # Image push options
    p_push.add_argument("--landscape", action="store_true", help="推图片时使用横屏 768x552（默认竖屏 552x768）")
    p_push.add_argument("--fit", default="cover", choices=["cover", "contain", "stretch"], help="推图片裁剪模式")
    p_push.add_argument("--dither", default="atkinson", choices=["atkinson", "floyd", "none"], help="推图片四色抖动算法")
    p_push.add_argument("--save-preview", default=None, help="推图片时保存本地四色模拟预览图")
    p_push.set_defaults(func=_cmd_push)

    # 2) page
    p_page = sub.add_parser("page", help="管理轮播配置、页面列表、离线预览与数据调试")
    page_sub = p_page.add_subparsers(dest="page_cmd", required=True)

    p_pi = page_sub.add_parser("init", help="生成默认配置 (~/.config/moink/config.toml) 及公司 Plan 扩展脚本")
    _add_config_arg(p_pi)
    p_pi.add_argument("--city", default="上海", help="默认天气城市（留空按出口 IP 定位）")
    p_pi.add_argument("--force", action="store_true", help="覆盖已有配置文件与示例脚本")
    p_pi.set_defaults(func=_cmd_page_init)

    p_pl = page_sub.add_parser("ls", help="查看已配置的轮播页与当前游标/固定状态")
    _add_config_arg(p_pl)
    p_pl.add_argument("--json", action="store_true")
    p_pl.set_defaults(func=_cmd_page_ls)

    p_pp = page_sub.add_parser("preview", help="离线生成单页或全部轮播页的四色预览图")
    p_pp.add_argument("page_id", nargs="?", default=None, help="指定页面 ID（省略则预览全部页面）")
    _add_config_arg(p_pp)
    p_pp.add_argument("--all", action="store_true", help="预览全部页面")
    p_pp.add_argument("--out-dir", default="preview_out", help="预览输出目录")
    p_pp.add_argument("--refresh", action="store_true", help="忽略本地源缓存，强制重新拉取")
    p_pp.add_argument("--save-bin", action="store_true", help="同时输出 106,000 B 原始帧 .bin")
    p_pp.set_defaults(func=_cmd_page_preview)

    p_pinsp = page_sub.add_parser("inspect", help="采集并打印指定页面的原始结构化 JSON（调试数据源）")
    p_pinsp.add_argument("page_id", help="页面 ID（如 calendar / ai）")
    _add_config_arg(p_pinsp)
    p_pinsp.add_argument("--refresh", action="store_true", help="忽略本地源缓存，强制重新拉取")
    p_pinsp.set_defaults(func=_cmd_page_inspect)

    p_pun = page_sub.add_parser("unpin", help="解除页面固定，恢复按配置自动轮播")
    p_pun.set_defaults(func=_cmd_page_unpin)

    # 3) service
    p_svc = sub.add_parser("service", help="管理 macOS launchd 后台定时推送服务")
    svc_sub = p_svc.add_subparsers(dest="service_cmd", required=True)

    p_ss = svc_sub.add_parser("start", help="安装并启动后台定时轮播服务")
    _add_config_arg(p_ss)
    _add_conn_args(p_ss)
    p_ss.add_argument("--interval", default=None, help="唤醒间隔（如 5m / 300，默认取配置 tick_interval）")
    p_ss.add_argument("--no-keepalive", action="store_true", help="关闭无变化 PING 续期")
    p_ss.set_defaults(func=_cmd_service_start)

    p_st = svc_sub.add_parser("stop", help="停止并卸载后台定时推送服务")
    p_st.set_defaults(func=_cmd_service_stop)

    p_sst = svc_sub.add_parser("status", help="查看后台服务运行状态与最近日志摘要")
    p_sst.add_argument("--json", action="store_true")
    p_sst.set_defaults(func=_cmd_service_status)

    p_sl = svc_sub.add_parser("logs", help="查看后台服务日志")
    p_sl.add_argument("-n", "--lines", type=int, default=40, help="显示最近行数（默认 40）")
    p_sl.add_argument("--err", action="store_true", help="查看错误日志 (service.err.log)")
    p_sl.add_argument("-f", "--follow", action="store_true", help="实时跟踪日志输出")
    p_sl.set_defaults(func=_cmd_service_logs)

    # 4) wp (alias: wallpaper)
    p_wp = sub.add_parser(
        "wp",
        aliases=["wallpaper"],
        help="管理设备端空闲壁纸库（最多 8 张）",
    )
    wp_sub = p_wp.add_subparsers(dest="wp_cmd", required=True)

    p_wl = wp_sub.add_parser("ls", help="查看壁纸槽位列表、当前状态与空闲轮换策略")
    _add_conn_args(p_wl)
    p_wl.add_argument("--json", action="store_true")
    p_wl.set_defaults(func=_cmd_wp_ls)

    p_wa = wp_sub.add_parser("add", help="上传一张或多张本地图片存入壁纸库")
    p_wa.add_argument("paths", nargs="+", help="一张或多张图片路径 (PNG/JPG/WebP 等)")
    _add_conn_args(p_wa)
    p_wa.add_argument("--panel", default="A1", choices=["A0", "A1", "a0", "a1"])
    p_wa.add_argument("--landscape", action="store_true")
    p_wa.add_argument("--fit", default="cover", choices=["cover", "contain", "stretch"])
    p_wa.add_argument("--dither", default="atkinson", choices=["atkinson", "floyd", "none"])
    p_wa.add_argument("--show", action="store_true", help="存入后立即刷屏显示（批量时显示最后一张）")
    p_wa.add_argument("--wait", action="store_true", help="配合 --show 等待物理刷屏完成")
    p_wa.add_argument("--save-preview", default=None, help="本地保存四色模拟图（单张传文件，批量传目录）")
    p_wa.add_argument("--dry-run", action="store_true", help="仅转换打包不上传")
    p_wa.set_defaults(func=_cmd_wp_add)

    p_won = wp_sub.add_parser("on", help="快捷开启空闲自动切壁纸（默认 10m）")
    p_won.add_argument("idle", nargs="?", default="10m", help="无推送超时（如 10m / 30m / 1h）")
    p_won.add_argument("--rotate", default=None, help="同时设置轮换间隔（如 30m / 1h / off）")
    _add_conn_args(p_won)
    p_won.set_defaults(func=_cmd_wp_on)

    p_woff = wp_sub.add_parser("off", help="快捷关闭空闲自动切壁纸（保留已存壁纸）")
    _add_conn_args(p_woff)
    p_woff.set_defaults(func=_cmd_wp_off)

    p_wc = wp_sub.add_parser("config", help="配置无推送切壁纸超时与壁纸轮换间隔")
    _add_conn_args(p_wc)
    p_wc.add_argument("--idle", default=None, help="无推送超时（如 10m / 600 / off）")
    p_wc.add_argument("--rotate", default=None, help="壁纸轮换间隔（如 30m / 1h / off）")
    p_wc.set_defaults(func=_cmd_wp_config)

    p_wsh = wp_sub.add_parser("show", help="立即切换显示指定槽号壁纸（省略槽号则切下一张）")
    p_wsh.add_argument("slot", nargs="?", type=_slot_arg, default=None, help="逻辑槽号 0..7")
    _add_conn_args(p_wsh)
    p_wsh.add_argument("--wait", action="store_true")
    p_wsh.set_defaults(func=_cmd_wp_show)

    p_wrm = wp_sub.add_parser("rm", help="删除指定槽号壁纸（O(1) 零 Flash 擦写）")
    p_wrm.add_argument("slot", type=_slot_arg, help="逻辑槽号 0..7")
    _add_conn_args(p_wrm)
    p_wrm.set_defaults(func=_cmd_wp_rm)

    p_wcl = wp_sub.add_parser("clear", help="清空设备端全部壁纸")
    _add_conn_args(p_wcl)
    p_wcl.set_defaults(func=_cmd_wp_clear)

    # 5) device
    p_device = sub.add_parser("device", help="管理硬件设备、连接扫描、配置与维护")
    device_sub = p_device.add_subparsers(dest="device_cmd", required=True)

    p_ds = device_sub.add_parser("status", help="查询硬件状态（电量、屏型、BLE 安全、壁纸概览）")
    _add_conn_args(p_ds)
    p_ds.add_argument("--json", action="store_true")
    p_ds.set_defaults(func=_cmd_device_status)

    p_dsc = device_sub.add_parser("scan", help="同时扫描 USB 串口与附近 MoInk BLE 设备")
    p_dsc.add_argument("--timeout", type=float, default=4.0, help="BLE 扫描秒数")
    p_dsc.add_argument("--ble-name", default=None, help="按名称过滤 BLE 设备")
    p_dsc.set_defaults(func=_cmd_device_scan)

    p_dsu = device_sub.add_parser("setup", help="配置硬件（整合板/屏型/翻转）与 BLE 安全模式")
    _add_conn_args(p_dsu)
    p_dsu.add_argument("--preset", default=None, choices=["default", "line", "board", "0", "1", "2"])
    p_dsu.add_argument("--panel", default=None, choices=["A0", "A1", "a0", "a1", "0", "1"])
    p_dsu.add_argument("--vrot", type=int, choices=[0, 1], default=None, help="上下倒装 0/1")
    p_dsu.add_argument("--ble-pin", default=None, help="切模式 B 传 6 位数字(如 482916)，切回模式 A 传 off")
    p_dsu.add_argument("--ble-unpair", action="store_true", help="清除设备端 BLE 绑定以换绑新 Mac")
    p_dsu.add_argument("--reboot", action="store_true", help="保存后立即安全软重启")
    p_dsu.add_argument("--no-mark-done", action="store_true", help="不标记首次引导完成")
    p_dsu.set_defaults(func=_cmd_device_setup)

    p_dc = device_sub.add_parser("clear", help="触发墨水屏清残影")
    _add_conn_args(p_dc)
    p_dc.add_argument("--cycles", type=int, default=2, choices=[1, 2, 3, 4])
    p_dc.add_argument("--wait", action="store_true")
    p_dc.set_defaults(func=_cmd_device_clear)

    p_dr = device_sub.add_parser("reboot", help="安全软重启设备（保持 GPIO2 自锁不掉电）")
    _add_conn_args(p_dr)
    p_dr.set_defaults(func=_cmd_device_reboot)

    # 6) doctor
    p_doc = sub.add_parser("doctor", help="一键自检环境、配置、USB/BLE 连通、硬件与后台服务")
    _add_config_arg(p_doc)
    _add_conn_args(p_doc)
    p_doc.add_argument("--offline", action="store_true", help="仅检查本机环境、配置与后台服务，不探测硬件")
    p_doc.add_argument("--no-ble", action="store_true", help="跳过 BLE 扫描与握手回退")
    p_doc.add_argument("--timeout", type=float, default=3.0, help="BLE 扫描秒数")
    p_doc.add_argument("--json", action="store_true", help="以 JSON 格式输出诊断结果")
    p_doc.set_defaults(func=_cmd_doctor)

    return ap


def main(argv: Optional[List[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        return int(args.func(args))
    except (MoinkTransportError, ValueError, FileNotFoundError, FileExistsError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
