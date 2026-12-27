"""Command-line interface for MoInk macOS USB / BLE push & preview.

Default transport mode is `--via auto`:
  1. Instant local USB probe (VID 0x303A) -> uses USB if plugged in.
  2. Otherwise falls back to BLE 5.0 (CoreBluetooth via bleak) -> MoInk Desk firmware.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import List, Optional

from .ble_transport import create_moink_client, scan_ble_devices
from .collector import collect_mac_snapshot
from .daemon import (
    install_launch_agent,
    invalidate_push_cache,
    push_image_once,
    run_watch_loop,
    uninstall_launch_agent,
)
from .protocol import PANEL_A0, PANEL_A1, encode_image_to_frame
from .renderer import make_eink_preview, prepare_arbitrary_image, render_mac_dashboard
from .transport import (
    MoinkDeviceNotFoundError,
    MoinkTransportError,
    list_usb_ports,
)

PRESET_MAP = {"default": 0, "line": 1, "board": 2, "0": 0, "1": 1, "2": 2}
PANEL_MAP = {"a0": PANEL_A0, "a1": PANEL_A1, "0": PANEL_A0, "1": PANEL_A1}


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
    with _open_client(args) as cli:
        info = cli.ping()
        ep = cli.port
    print(f"Target : {ep}")
    for k in (
        "ver",
        "api",
        "panel",
        "preset",
        "vrot",
        "disp",
        "disp_err",
        "bat_mv",
        "heap",
        "usb",
        "ble",
        "ble_sec",
        "bonded",
        "mtu",
    ):
        if k in info:
            print(f"{k:<8}: {info[k]}")
    if info.get("preset") != "2" or info.get("panel") != "A1":
        print("\n提示：若你使用的是 V1.0 整合板 + A1 屏，可运行一次：")
        print("  .venv/bin/python -m moink_push setup --preset board --panel A1 --reboot")
    return 0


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

    with _open_client(args) as cli:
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
            print(f"已切换 BLE 安全 -> {mode_desc}:", rep_b.get("raw"))
            print("提示：若本机之前配对过，请在 macOS 系统设置 → 蓝牙中先「忽略此设备」，再重新连接配对。")
        elif args.ble_unpair:
            rep_u = cli.ble_unpair()
            print("已清除设备端 BLE 绑定（可配对新 Mac）:", rep_u.get("raw"))

        if args.reboot or reboot_needed:
            print("正在安全软重启（保持 GPIO2 自锁，不掉电）…")
            rep_r = cli.reboot()
            print("重启响应:", rep_r.get("raw"))
    return 0


def _cmd_clear(args: argparse.Namespace) -> int:
    with _open_client(args) as cli:
        rep = cli.clear_ghosting(cycles=args.cycles)
        ep = cli.port
        print(f"清残影已触发 ({ep}):", rep.get("raw"))
        for key in (
            ep,
            f"usb:{args.port}" if args.port else None,
            f"ble:{args.ble_addr}" if args.ble_addr else None,
            f"ble:{args.ble_name}" if args.ble_name else None,
        ):
            if key:
                invalidate_push_cache(device_key=key)
        if args.wait:
            cli.wait_display_idle(timeout=90.0)
            print("清残影完成。")
    return 0


def _cmd_reboot(args: argparse.Namespace) -> int:
    with _open_client(args) as cli:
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
            force=args.force,
            wait_done=args.wait,
            dry_run=args.dry_run,
        )
    except MoinkDeviceNotFoundError as exc:
        if args.quiet_offline:
            print(f"[{time.strftime('%H:%M:%S')}] offline: {exc}")
            return 0
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    ep = f", via={res['endpoint']}" if res.get("endpoint") else ""
    print(f"结果: {res['action']}{ep} (sha256={res['sha256'][:12]})")
    return 0


def _cmd_image(args: argparse.Namespace) -> int:
    img, eff_dither = prepare_arbitrary_image(
        args.path,
        portrait=not args.landscape,
        fit=args.fit,
        dither=args.dither,
    )
    if args.save_preview:
        prev = make_eink_preview(img)
        prev.save(args.save_preview)
        print(f"预览已保存 -> {args.save_preview}")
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
        wait_done=args.wait,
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
    )
    print(f"已安装并启动 macOS 定时后台任务: {plist}")
    print(f"传输通道: {via} | 刷新周期: 每 {args.interval} 秒（无变化自动跳过，离线静默退出）")
    if via in ("auto", "ble"):
        print("提示：若首次走 BLE，建议先在前台跑一次 `moink_push scan` 触发并允许 macOS 蓝牙权限。")
    print("日志目录: ~/.cache/moink-push/agent.log")
    return 0


def _cmd_uninstall_agent(_args: argparse.Namespace) -> int:
    removed = uninstall_launch_agent()
    print("已卸载后台定时任务。" if removed else "未找到已安装的后台任务。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="moink_push",
        description="Mac -> MoInk 3.98 寸四色墨水屏 USB / BLE 绘图与定时推送工具",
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

    # status
    p = sub.add_parser("status", help="查询硬件状态 (默认 auto: USB 优先，回退 BLE)")
    _add_conn_args(p)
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
    p.add_argument("--force", action="store_true", help="强制推送（忽略变化检测）")
    p.add_argument("--wait", action="store_true", help="等待物理刷屏完成")
    p.add_argument("--dry-run", action="store_true", help="只打包不发送")
    p.add_argument("--quiet-offline", action="store_true", help="设备未连接时以退出码 0 退出（供 launchd）")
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
    p.add_argument("--wait", action="store_true")
    p.set_defaults(func=_cmd_watch)

    # install-agent
    p = sub.add_parser("install-agent", help="安装 macOS launchd 后台定时推送任务")
    _add_conn_args(p)
    p.add_argument("--interval", type=int, default=120, help="刷新间隔（秒），默认 120")
    p.add_argument("--landscape", action="store_true")
    p.add_argument("--custom-json", default=None)
    p.add_argument("--custom-cmd", default=None)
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
    except MoinkTransportError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
