"""Command-line interface for MoInk macOS USB / BLE push, wallpaper & diagnostics.

Supports short command `moink ...` (via pyproject.toml console script) as well as
`python -m moink_push ...`.

Default transport mode is `--via auto`:
  1. Instant local USB probe (VID 0x303A) -> uses USB if plugged in.
  2. Otherwise falls back to BLE 5.0 (CoreBluetooth via bleak) -> MoInk Desk firmware.
"""

from __future__ import annotations

import argparse
import json
import os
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
from .collector import collect_mac_snapshot
from .daemon import (
    DEFAULT_LOCK_FILE,
    install_launch_agent,
    push_image_once,
    push_instance_lock,
    run_watch_loop,
    uninstall_launch_agent,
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
from .renderer import make_eink_preview, prepare_arbitrary_image, render_mac_dashboard
from .transport import list_usb_ports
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
            # os.path.samefile handles symlinks, hard links, and macOS/Windows case-insensitive volumes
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


def _format_status_human(endpoint: Optional[str], info: Dict[str, str]) -> str:
    lines: List[str] = []
    dev_id = info.get("id")
    ep_s = f"{endpoint}" + (f" (ID: {dev_id})" if dev_id else "")
    lines.append(f"设备连接 : {ep_s}")

    ver = info.get("ver", "?")
    api = info.get("api", "?")
    panel = info.get("panel", "?")
    preset = info.get("preset", "?")
    preset_txt = PRESET_LABEL.get(preset, f"自定义 (preset={preset})")
    vrot = "倒装 180°" if info.get("vrot") == "1" else "正装"
    lines.append(f"固件硬件 : {ver} (api={api}) · {panel} 屏 · {preset_txt} · {vrot}")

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
    heap_txt = ""
    if heap and heap.isdigit():
        heap_txt = f" · 剩余内存 {int(heap) / 1024:.1f} KB"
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
    if info.get("wp_idle", "0") == "0":
        wp_policy = "自动切图关闭"
    else:
        wp_policy = f"空闲 {wp_idle} 切换 · 轮换 {wp_rot}"
    lines.append(f"空闲壁纸 : {wp_cnt}/{WP_MAX_SLOTS} 张（当前 {wp_act} · 槽 #{wp_cur} · {wp_policy}）")

    if preset != "2" or panel != "A1":
        lines.append("")
        lines.append("提示：若你使用的是 V1.0 整合板 + A1 屏，可运行一次：")
        lines.append("  moink setup --preset board --panel A1 --reboot")
    return "\n".join(lines)


def _cmd_ports(_args: argparse.Namespace) -> int:
    ports = list_usb_ports()
    if not ports:
        print("未发现任何串口。")
        return 0
    for p in ports:
        vid_s = f"VID=0x{p.vid:04X} PID=0x{p.pid:04X}" if p.vid is not None else "virtual"
        mark = "  <-- ESP32-C3 (MoInk)" if p.vid == 0x303A else ""
        print(f"{p.device:<36} {vid_s:<22} {p.description}{mark}")
    return 0


def _cmd_scan(args: argparse.Namespace) -> int:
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


def _cmd_status(args: argparse.Namespace) -> int:
    with push_instance_lock(DEFAULT_LOCK_FILE), _open_client(args) as cli:
        info = cli.ping()
        ep = cli.port
        dev_id = cli.device_id
    if args.json:
        payload = {"endpoint": ep, "device_id": dev_id, "info": info}
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    print(_format_status_human(ep, info))
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    checks = run_doctor(
        offline=args.offline,
        scan_ble=not args.no_ble,
        ble_timeout=args.timeout,
        via=args.via,
        port=args.port,
        ble_addr=args.ble_addr,
        ble_name=args.ble_name,
    )
    has_fail = any(c.status == "fail" for c in checks)
    if args.json:
        print(
            json.dumps(
                {"ok": not has_fail, "checks": [c.to_dict() for c in checks]},
                indent=2,
                ensure_ascii=False,
            )
        )
        return 1 if has_fail else 0

    icons = {"ok": "✅", "warn": "⚠️", "fail": "❌"}
    print("== MoInk 自检报告 ==")
    for c in checks:
        print(f"{icons.get(c.status, '?')} [{c.name}] {c.summary}")
        if c.hint:
            print(f"   → {c.hint}")
    return 1 if has_fail else 0


def _parse_ble_pin(raw: str) -> Optional[int]:
    s = raw.strip().lower()
    if s in ("off", "none", "clear", "a", "just_works"):
        return None
    if len(s) != 6 or not s.isdigit():
        raise MoinkTransportError("BLE 配对码必须是 6 位数字（如 482916），或传 off 切回模式 A")
    return int(s)


def _cmd_setup(args: argparse.Namespace) -> int:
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


def _cmd_wp_status(args: argparse.Namespace) -> int:
    with push_instance_lock(DEFAULT_LOCK_FILE), _open_client(args) as cli:
        info = cli.ping()
        ep = cli.port
        dev_id = cli.device_id
    cnt, cur, idle_val, rot_val = _parse_wp_status_fields(info)

    if args.json:
        print(
            json.dumps(
                {
                    "endpoint": ep,
                    "device_id": dev_id,
                    "wp_cnt": cnt,
                    "wp_cur": cur,
                    "wp_act": info.get("wp_act") == "1",
                    "wp_idle": idle_val,
                    "wp_rot": rot_val,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0
    act = _display_mode_label(info)
    print(f"设备连接 : {ep}" + (f" (ID: {dev_id})" if dev_id else ""))
    print(f"已存壁纸 : {cnt} / {WP_MAX_SLOTS}（当前槽号: #{cur}）")
    print(f"当前显示 : {act}")
    print(f"空闲切图 : {_fmt_duration(str(idle_val))}")
    print(f"壁纸轮换 : {_fmt_duration(str(rot_val))}")
    return 0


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
        print("警告：本地壁纸索引写盘失败，请检查 ~/.cache/moink-push 权限。", file=sys.stderr)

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
    print(f"设备壁纸库 ({ep} · {cnt}/{WP_MAX_SLOTS} 张 · 空闲切图={idle_s} · 轮换={rot_s})")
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

    # Validate ALL preview output paths BEFORE reading/writing to guarantee zero source overwrites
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

    # Write previews atomically only AFTER every input image has been read and validated
    for _p, _frame, out_prev, prev_img in prepared:
        if out_prev is not None and prev_img is not None:
            _save_image_atomic(prev_img, out_prev)
            print(f"壁纸模拟预览已保存 -> {out_prev}")

    if args.dry_run:
        print(f"dry-run 完成：共转换 {len(prepared)} 张壁纸（每张 {len(prepared[0][1])} B）")
        return 0

    uploaded = 0
    with push_instance_lock(DEFAULT_LOCK_FILE), _open_client(args) as cli:
        # Verify firmware supports wallpaper BEFORE sending any frame (protects old firmware from clobbering screen)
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
                # Save first without waiting for display so local index & cache record immediately on OK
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


def _cmd_clear(args: argparse.Namespace) -> int:
    with push_instance_lock(DEFAULT_LOCK_FILE), _open_client(args) as cli:
        rep = cli.clear_ghosting(cycles=args.cycles)
        ep = cli.port
        print(f"清残影已触发 ({ep}):", rep.get("raw"))
        if args.wait:
            cli.wait_display_idle(timeout=90.0)
            print("清残影完成。")
    return 0


def _cmd_reboot(args: argparse.Namespace) -> int:
    with push_instance_lock(DEFAULT_LOCK_FILE), _open_client(args) as cli:
        rep = cli.reboot()
        print(f"重启响应 ({cli.port}):", rep.get("raw"))
    return 0


def _cmd_preview(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)

    snap = collect_mac_snapshot(
        custom_json_path=args.custom_json,
        custom_cmd=args.custom_cmd,
    )
    img = render_mac_dashboard(snap, landscape=args.landscape)
    eink = make_eink_preview(img)

    raw_path = out_dir / ("preview_landscape_raw.png" if args.landscape else "preview_portrait_raw.png")
    sim_path = out_dir / ("preview_landscape_eink.png" if args.landscape else "preview_portrait_eink.png")
    img.save(raw_path)
    eink.save(sim_path)
    print(f"纯四色图  -> {raw_path}")
    print(f"墨水屏模拟 -> {sim_path}")

    if args.save_bin:
        frame = encode_image_to_frame(img, dither="none", panel=PANEL_A1)
        bin_path = out_dir / "preview_frame.bin"
        bin_path.write_bytes(frame)
        print(f"2bpp 帧   -> {bin_path} ({len(frame)} B)")
    return 0


def _cmd_push(args: argparse.Namespace) -> int:
    snap = collect_mac_snapshot(
        custom_json_path=args.custom_json,
        custom_cmd=args.custom_cmd,
    )
    img = render_mac_dashboard(snap, landscape=args.landscape)
    try:
        res = push_image_once(
            img,
            via=args.via,
            port=args.port,
            ble_addr=args.ble_addr,
            ble_name=args.ble_name,
            dither="none",
            panel=PANEL_MAP[args.panel.lower()],
            skip_unchanged=args.skip_unchanged,
            keepalive_if_skipped=args.keepalive,
            force=args.force,
            wait_done=args.wait,
            dry_run=args.dry_run,
            lock_file=None if args.dry_run else DEFAULT_LOCK_FILE,
        )
    except (MoinkDeviceNotFoundError, MoinkBusyError) as exc:
        if args.quiet_offline:
            print(f"[{time.strftime('%H:%M:%S')}] skipped: {exc}")
            return 0
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    ep = f", via={res['endpoint']}" if res.get("endpoint") else ""
    print(f"结果: {res['action']}{ep} (sha256={res['sha256'][:12]})")
    return 0


def _cmd_image(args: argparse.Namespace) -> int:
    preview_out = _plan_preview_outputs([args.path], args.save_preview)[0]
    img, eff_dither = prepare_arbitrary_image(
        args.path,
        portrait=not args.landscape,
        fit=args.fit,
        dither=args.dither,
    )
    if preview_out is not None:
        prev = make_eink_preview(img)
        _save_image_atomic(prev, preview_out)
        print(f"预览已保存 -> {preview_out}")
    if args.dry_run:
        frame = encode_image_to_frame(img, dither=eff_dither, panel=PANEL_MAP[args.panel.lower()])
        print(f"dry-run 完成，帧大小 {len(frame)} B")
        return 0

    res = push_image_once(
        img,
        via=args.via,
        port=args.port,
        ble_addr=args.ble_addr,
        ble_name=args.ble_name,
        dither=eff_dither,
        panel=PANEL_MAP[args.panel.lower()],
        skip_unchanged=False,
        force=True,
        wait_done=args.wait,
        lock_file=DEFAULT_LOCK_FILE,
    )
    print(f"已推送图片 ({res.get('endpoint')}): {res['bytes']} B (sha256={res['sha256'][:12]})")
    return 0


def _cmd_watch(args: argparse.Namespace) -> int:
    def render_one():
        snap = collect_mac_snapshot(
            custom_json_path=args.custom_json,
            custom_cmd=args.custom_cmd,
        )
        return render_mac_dashboard(snap, landscape=args.landscape)

    via_label = args.via or ("usb" if args.port else ("ble" if (args.ble_addr or args.ble_name) else "auto"))
    print(f"开始定时推送（通道 {via_label}，每 {args.interval} 秒，变化时刷新）。按 Ctrl+C 退出。")
    return run_watch_loop(
        render_one,
        interval_s=args.interval,
        via=args.via,
        port=args.port,
        ble_addr=args.ble_addr,
        ble_name=args.ble_name,
        panel=PANEL_MAP[args.panel.lower()],
        skip_unchanged=not args.force,
        keepalive=args.keepalive,
        wait_done=args.wait,
        lock_file=DEFAULT_LOCK_FILE,
    )


def _cmd_install_agent(args: argparse.Namespace) -> int:
    via = args.via or ("usb" if args.port else ("ble" if (args.ble_addr or args.ble_name) else "auto"))
    plist = install_launch_agent(
        interval_s=args.interval,
        via=via,
        port=args.port,
        ble_addr=args.ble_addr,
        ble_name=args.ble_name,
        landscape=args.landscape,
        custom_json=args.custom_json,
        custom_cmd=args.custom_cmd,
        keepalive=args.keepalive,
    )
    print(f"已安装并启动 macOS 定时后台任务: {plist}")
    print(f"传输通道: {via} | 刷新周期: 每 {args.interval} 秒（无变化自动跳过，离线静默退出）")
    if via in ("auto", "ble"):
        print("提示：若首次走 BLE，建议先在前台跑一次 `moink scan` 触发并允许 macOS 蓝牙权限。")
    print("日志目录: ~/.cache/moink-push/agent.log")
    return 0


def _cmd_uninstall_agent(_args: argparse.Namespace) -> int:
    removed = uninstall_launch_agent()
    print("已卸载后台定时任务。" if removed else "未找到已安装的后台任务。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="moink",
        description="Mac -> MoInk 3.98 寸四色墨水屏 USB / BLE 绘图、壁纸与定时推送工具",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    # ports
    p = sub.add_parser("ports", help="列出本机 USB 串口设备")
    p.set_defaults(func=_cmd_ports)

    # scan
    p = sub.add_parser("scan", help="同时扫描 USB 串口与附近 MoInk BLE 设备")
    p.add_argument("--timeout", type=float, default=4.0, help="BLE 扫描秒数")
    p.add_argument("--ble-name", default=None, help="按名称过滤 BLE 设备")
    p.set_defaults(func=_cmd_scan)

    # doctor
    p = sub.add_parser("doctor", help="一键自检环境、USB/BLE 连通、硬件配置与后台任务")
    _add_conn_args(p)
    p.add_argument("--offline", action="store_true", help="仅检查本机环境与后台任务，不探测硬件")
    p.add_argument("--no-ble", action="store_true", help="跳过 BLE 扫描与握手回退")
    p.add_argument("--timeout", type=float, default=3.0, help="BLE 扫描秒数")
    p.add_argument("--json", action="store_true", help="以 JSON 格式输出诊断结果")
    p.set_defaults(func=_cmd_doctor)

    # status
    p = sub.add_parser("status", help="查询硬件状态 (默认 auto: USB 优先，回退 BLE)")
    _add_conn_args(p)
    p.add_argument("--json", action="store_true", help="以 JSON 格式输出原始状态")
    p.set_defaults(func=_cmd_status)

    # setup
    p = sub.add_parser("setup", help="配置硬件（整合板/屏型/翻转）与 BLE 安全模式（A 免码 / B 6位PIN / 解绑）")
    _add_conn_args(p)
    p.add_argument("--preset", default=None, choices=["default", "line", "board", "0", "1", "2"])
    p.add_argument("--panel", default=None, choices=["A0", "A1", "a0", "a1", "0", "1"])
    p.add_argument("--vrot", type=int, choices=[0, 1], default=None, help="上下倒装 0/1")
    p.add_argument("--ble-pin", default=None, help="切模式 B 传 6 位数字(如 482916)，切回默认模式 A 传 off")
    p.add_argument("--ble-unpair", action="store_true", help="清除设备端 BLE 绑定以换绑新 Mac")
    p.add_argument("--reboot", action="store_true", help="保存后立即安全软重启")
    p.add_argument("--no-mark-done", action="store_true", help="不标记首次引导完成")
    p.set_defaults(func=_cmd_setup)

    # clear
    p = sub.add_parser("clear", help="触发墨水屏清残影")
    _add_conn_args(p)
    p.add_argument("--cycles", type=int, default=2, choices=[1, 2, 3, 4])
    p.add_argument("--wait", action="store_true")
    p.set_defaults(func=_cmd_clear)

    # reboot
    p = sub.add_parser("reboot", help="安全软重启设备（保持 GPIO2 自锁不掉电）")
    _add_conn_args(p)
    p.set_defaults(func=_cmd_reboot)

    # preview
    p = sub.add_parser("preview", help="采集当前 Mac 信息并在本地生成四色预览图（无需硬件）")
    p.add_argument("--out-dir", default="preview_out", help="输出目录")
    p.add_argument("--landscape", action="store_true", help="横屏 768x552（默认竖屏 552x768）")
    p.add_argument("--custom-json", default=None, help="自定义信息 JSON 文件路径")
    p.add_argument("--custom-cmd", default=None, help="输出自定义 JSON 或文本的命令")
    p.add_argument("--save-bin", action="store_true", help="同时保存 106,000 B 原始帧 .bin")
    p.set_defaults(func=_cmd_preview)

    # push
    p = sub.add_parser("push", help="采集并推送一次当前 Mac 看板到屏幕（默认 auto: USB 优先，回退 BLE）")
    _add_conn_args(p)
    p.add_argument("--panel", default="A1", choices=["A0", "A1", "a0", "a1"])
    p.add_argument("--landscape", action="store_true")
    p.add_argument("--custom-json", default=None)
    p.add_argument("--custom-cmd", default=None)
    p.add_argument("--skip-unchanged", action="store_true", help="与上次画面完全一致时跳过刷屏")
    p.add_argument("--keepalive", action="store_true", help="跳过刷屏时发轻量 PING 续期空闲壁纸计时（若已切壁纸或上次刷屏异常则自动补推）")
    p.add_argument("--force", action="store_true", help="强制推送（忽略变化检测）")
    p.add_argument("--wait", action="store_true", help="等待物理刷屏完成")
    p.add_argument("--dry-run", action="store_true", help="只打包不发送")
    p.add_argument("--quiet-offline", action="store_true", help="设备未连接或忙时以退出码 0 退出（供 launchd）")
    p.set_defaults(func=_cmd_push)

    # image
    p = sub.add_parser("image", help="将任意本地图片转换四色并推送到屏幕")
    p.add_argument("path", help="图片路径 (PNG/JPG/WebP 等)")
    _add_conn_args(p)
    p.add_argument("--panel", default="A1", choices=["A0", "A1", "a0", "a1"])
    p.add_argument("--landscape", action="store_true")
    p.add_argument("--fit", default="cover", choices=["cover", "contain", "stretch"])
    p.add_argument("--dither", default="atkinson", choices=["atkinson", "floyd", "none"])
    p.add_argument("--save-preview", default=None, help="保存抖动后的墨水屏模拟图")
    p.add_argument("--wait", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=_cmd_image)

    # watch
    p = sub.add_parser("watch", help="前台定时采集并推送（默认每 120 秒，auto 通道）")
    _add_conn_args(p)
    p.add_argument("--interval", type=int, default=120, help="刷新间隔（秒），建议 60~300")
    p.add_argument("--panel", default="A1", choices=["A0", "A1", "a0", "a1"])
    p.add_argument("--landscape", action="store_true")
    p.add_argument("--custom-json", default=None)
    p.add_argument("--custom-cmd", default=None)
    p.add_argument("--force", action="store_true", help="每轮都刷（不跳过相同画面）")
    p.add_argument("--keepalive", action="store_true", help="画面无变化跳过时发送轻量 PING 续期，防静态看板误切壁纸")
    p.add_argument("--wait", action="store_true")
    p.set_defaults(func=_cmd_watch)

    # wallpaper (short alias: wp)
    p_wp = sub.add_parser(
        "wallpaper",
        aliases=["wp"],
        help="管理设备端空闲壁纸库（别名 wp；最多 8 张，默认关闭自动切图，开启后默认 30 分钟轮换）",
    )
    wp_sub = p_wp.add_subparsers(dest="wp_cmd", required=True)

    p_ws = wp_sub.add_parser("status", help="查看壁纸数量、当前状态与空闲轮换策略")
    _add_conn_args(p_ws)
    p_ws.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_ws.set_defaults(func=_cmd_wp_status)

    p_wl = wp_sub.add_parser("ls", help="列出设备端壁纸槽位及本机记录的文件名")
    _add_conn_args(p_wl)
    p_wl.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_wl.set_defaults(func=_cmd_wp_ls)

    p_wa = wp_sub.add_parser("add", help="上传一张或多张本地图片存入壁纸库（满 8 张报错提示先删）")
    p_wa.add_argument("paths", nargs="+", help="一张或多张图片路径 (PNG/JPG/WebP 等)")
    _add_conn_args(p_wa)
    p_wa.add_argument("--panel", default="A1", choices=["A0", "A1", "a0", "a1"])
    p_wa.add_argument("--landscape", action="store_true")
    p_wa.add_argument("--fit", default="cover", choices=["cover", "contain", "stretch"])
    p_wa.add_argument("--dither", default="atkinson", choices=["atkinson", "floyd", "none"])
    p_wa.add_argument("--show", action="store_true", help="存入后立即刷屏显示（批量时显示最后一张）")
    p_wa.add_argument("--wait", action="store_true", help="配合 --show 等待物理刷屏完成")
    p_wa.add_argument("--save-preview", default=None, help="本地保存四色模拟图（单张传文件路径，批量传目录）")
    p_wa.add_argument("--dry-run", action="store_true", help="仅转换打包不上传")
    p_wa.set_defaults(func=_cmd_wp_add)

    p_won = wp_sub.add_parser("on", help="快捷开启空闲自动切壁纸（默认 10m；保留默认 30 分钟轮换）")
    p_won.add_argument("idle", nargs="?", default="10m", help="无推送超时（如 10m / 30m / 1h，默认 10m）")
    p_won.add_argument("--rotate", default=None, help="同时设置轮换间隔（如 30m / 1h / off）")
    _add_conn_args(p_won)
    p_won.set_defaults(func=_cmd_wp_on)

    p_woff = wp_sub.add_parser("off", help="快捷关闭空闲自动切壁纸（保留已存壁纸）")
    _add_conn_args(p_woff)
    p_woff.set_defaults(func=_cmd_wp_off)

    p_wc = wp_sub.add_parser("config", help="配置无推送切壁纸超时与壁纸定时轮换间隔")
    _add_conn_args(p_wc)
    p_wc.add_argument("--idle", default=None, help="无推送超时（如 10m / 600 / off，默认关闭）")
    p_wc.add_argument("--rotate", default=None, help="壁纸轮换间隔（如 30m / 1800 / 1h / off，默认 30 分钟）")
    p_wc.set_defaults(func=_cmd_wp_config)

    p_wsh = wp_sub.add_parser("show", help="立即切换显示指定槽号壁纸（不传槽号则切下一张）")
    p_wsh.add_argument("slot", nargs="?", type=_slot_arg, default=None, help="逻辑槽号 0..7（省略表示下一张）")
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

    # install-agent
    p = sub.add_parser("install-agent", help="安装 macOS launchd 后台定时推送任务")
    _add_conn_args(p)
    p.add_argument("--interval", type=int, default=120, help="刷新间隔（秒），默认 120")
    p.add_argument("--landscape", action="store_true")
    p.add_argument("--custom-json", default=None)
    p.add_argument("--custom-cmd", default=None)
    p.add_argument("--keepalive", action="store_true", help="跳过刷屏时发轻量 PING 续期，防静态看板误切壁纸")
    p.set_defaults(func=_cmd_install_agent)

    # uninstall-agent
    p = sub.add_parser("uninstall-agent", help="卸载 macOS launchd 后台定时任务")
    p.set_defaults(func=_cmd_uninstall_agent)

    return ap


def main(argv: Optional[List[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        return int(args.func(args))
    except (MoinkTransportError, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
