"""One-shot environment, USB/BLE transport, firmware, and launchd diagnostics (`moink doctor`)."""

from __future__ import annotations

import importlib
import os
import plistlib
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .base_client import MoinkBusyError, MoinkDeviceNotFoundError, MoinkTransportError
from .ble_transport import MoinkClient, create_moink_client, scan_ble_devices
from .daemon import (
    AGENT_LABEL,
    DEFAULT_CACHE_DIR,
    DEFAULT_LOCK_FILE,
    _is_launchctl_not_loaded,
    launch_agent_path,
    push_instance_lock,
)
from .transport import ESP32C3_VID, list_usb_ports


@dataclass
class DoctorCheck:
    name: str
    status: str  # "ok" | "warn" | "fail"
    summary: str
    hint: Optional[str] = None
    details: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        if d["hint"] is None:
            del d["hint"]
        if d["details"] is None:
            del d["details"]
        return d


def _tail_lines(path: Path, max_lines: int = 5) -> List[str]:
    try:
        if not path.exists():
            return []
        lines = [ln.rstrip() for ln in path.read_text(encoding="utf-8", errors="replace").splitlines()]
        return [ln for ln in lines if ln][-max_lines:]
    except Exception:
        return []


def check_environment() -> DoctorCheck:
    missing: List[str] = []
    versions: Dict[str, str] = {"python": sys.version.split()[0]}
    for mod, pkg in (("PIL", "pillow"), ("serial", "pyserial"), ("bleak", "bleak"), ("psutil", "psutil")):
        try:
            m = importlib.import_module(mod)
            versions[pkg] = str(getattr(m, "__version__", "ok"))
        except Exception:
            missing.append(pkg)

    moink_bin = shutil.which("moink")
    versions["moink_bin"] = moink_bin or ""

    if missing:
        return DoctorCheck(
            name="运行环境",
            status="fail",
            summary=f"缺少依赖: {', '.join(missing)}",
            hint="请在项目虚拟环境中安装依赖：.venv/bin/pip install -e .",
            details=versions,
        )
    if not moink_bin:
        return DoctorCheck(
            name="运行环境",
            status="warn",
            summary=f"Python {versions['python']} 依赖齐备，但 PATH 中未找到 `moink` 短命令",
            hint="可软链到 ~/.local/bin/moink 或直接使用 .venv/bin/moink",
            details=versions,
        )
    return DoctorCheck(
        name="运行环境",
        status="ok",
        summary=f"Python {versions['python']} · 依赖齐备 · {moink_bin}",
        details=versions,
    )


def check_usb_ports() -> DoctorCheck:
    try:
        ports = list_usb_ports()
    except Exception as exc:
        return DoctorCheck(
            name="USB 串口",
            status="fail",
            summary=f"枚举串口失败: {exc}",
        )
    c3 = [p for p in ports if p.vid == ESP32C3_VID]
    if c3:
        devs = [p.device for p in c3]
        return DoctorCheck(
            name="USB 串口",
            status="ok",
            summary=f"检测到 {len(c3)} 个 ESP32-C3 设备: {', '.join(devs)}",
            details={"esp32c3": devs, "total_ports": len(ports)},
        )
    return DoctorCheck(
        name="USB 串口",
        status="warn",
        summary="未检测到 ESP32-C3 USB 串口（VID 0x303A）",
        hint="若插线使用 V1.0 整合板，请按一下机身按键开机；无线使用时走 BLE 即可忽略此项",
        details={"esp32c3": [], "total_ports": len(ports)},
    )


def check_ble_scan(timeout: float = 3.0, ble_name: Optional[str] = None) -> DoctorCheck:
    try:
        devs = scan_ble_devices(timeout=timeout, name_filter=ble_name)
    except Exception as exc:
        return DoctorCheck(
            name="BLE 扫描",
            status="warn",
            summary=f"BLE 扫描异常: {exc}",
            hint="请在 macOS「系统设置 → 隐私与安全性 → 蓝牙」中允许终端/Python 使用蓝牙",
        )
    if devs:
        desc = ", ".join(f"{d.name} ({d.rssi} dBm)" for d in devs[:3])
        return DoctorCheck(
            name="BLE 扫描",
            status="ok",
            summary=f"发现 {len(devs)} 台 MoInk 蓝牙设备: {desc}",
            details={"devices": [{"name": d.name, "address": d.address, "rssi": d.rssi} for d in devs]},
        )
    return DoctorCheck(
        name="BLE 扫描",
        status="warn",
        summary=f"未扫描到 MoInk BLE 设备（{timeout:.1f}s）",
        hint="确认设备已刷入 moink_desk 固件并已开机（若已配对连接在另一台主机上，广播会暂停）",
        details={"devices": []},
    )


def check_device_handshake(
    *,
    via: Optional[str] = None,
    port: Optional[str] = None,
    ble_addr: Optional[str] = None,
    ble_name: Optional[str] = None,
    client_factory: Optional[Callable[[], MoinkClient]] = None,
    lock_file: Optional[Path] = DEFAULT_LOCK_FILE,
) -> List[DoctorCheck]:
    import contextlib

    lock_cm = (
        push_instance_lock(lock_file)
        if (lock_file is not None and client_factory is None)
        else contextlib.nullcontext()
    )
    try:
        with lock_cm:
            cli = (
                client_factory()
                if client_factory
                else create_moink_client(via=via, port=port, ble_addr=ble_addr, ble_name=ble_name)
            )
            with cli:
                info = cli.ping()
                ep = cli.port
    except MoinkBusyError as exc:
        return [
            DoctorCheck(
                name="设备握手",
                status="warn",
                summary="另一推图/设备操作正在进行中，已跳过握手以避免冲突",
                hint=f"待当前操作完成后再运行 moink doctor（{exc}）",
            )
        ]
    except MoinkDeviceNotFoundError as exc:
        return [
            DoctorCheck(
                name="设备握手",
                status="warn",
                summary="当前无在线 MoInk 设备（未连接硬件）",
                hint=str(exc),
            )
        ]
    except MoinkTransportError as exc:
        return [
            DoctorCheck(
                name="设备握手",
                status="fail",
                summary=f"握手失败: {exc}",
                hint="确认已刷入 moink_desk 固件；若切换过 BLE 安全模式，请在系统蓝牙设置中忽略设备后重连",
            )
        ]

    checks: List[DoctorCheck] = []
    ver = info.get("ver", "?")
    dev_id = info.get("id", "?")
    is_desk = "desk" in ver.lower()
    checks.append(
        DoctorCheck(
            name="设备握手",
            status="ok" if is_desk else "warn",
            summary=f"已连通 {ep} · ID={dev_id} · 固件 {ver}",
            hint=None if is_desk else "当前不是 moink_desk 固件，建议刷入 moink_desk_merged.bin",
            details={"endpoint": ep, "info": info},
        )
    )

    preset = info.get("preset")
    panel = info.get("panel")
    if preset == "2" and panel == "A1":
        checks.append(
            DoctorCheck(
                name="硬件配置",
                status="ok",
                summary="V1.0 整合板 (preset=2) + A1 屏",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                name="硬件配置",
                status="warn",
                summary=f"当前 preset={preset}, panel={panel}（非 V1.0 整合板 + A1 屏默认档）",
                hint="如为咸鱼 V1.0 整合板 + A1 屏，执行：moink setup --preset board --panel A1 --reboot",
            )
        )

    disp_err = info.get("disp_err", "0")
    bat_mv = int(info.get("bat_mv", "0") or 0)
    usb_on = info.get("usb") == "1"
    if disp_err not in ("", "0"):
        checks.append(
            DoctorCheck(
                name="屏幕与供电",
                status="fail",
                summary=f"最近一次刷屏报错 (disp_err={disp_err}) · 电池 {bat_mv / 1000:.2f}V",
                hint="检查屏幕排线接触及引脚预设，可尝试 moink clear --cycles 1 --wait 测试刷屏",
            )
        )
    elif bat_mv > 0 and bat_mv < 3550 and not usb_on:
        checks.append(
            DoctorCheck(
                name="屏幕与供电",
                status="warn",
                summary=f"屏幕正常 · 电池电压偏低 ({bat_mv / 1000:.2f}V，低于 3.45V 将自动保护关机)",
                hint="请插上 Type-C 或放上无线充底座充电",
            )
        )
    else:
        pwr = "USB 在线" if usb_on else "电池供电"
        bat_txt = f"{bat_mv / 1000:.2f}V" if bat_mv > 0 else "未测得"
        checks.append(
            DoctorCheck(
                name="屏幕与供电",
                status="ok",
                summary=f"刷屏正常 · {bat_txt}（{pwr}）",
            )
        )

    wp_cnt = int(info.get("wp_cnt", "0") or 0)
    wp_idle = int(info.get("wp_idle", "0") or 0)
    if wp_idle > 0 and wp_cnt == 0:
        checks.append(
            DoctorCheck(
                name="空闲壁纸",
                status="warn",
                summary=f"已开启空闲切壁纸（{wp_idle}s），但设备壁纸库为空 (0/8)",
                hint="上传至少一张壁纸：moink wp add ~/Pictures/photo.jpg",
            )
        )
    else:
        mode_s = f"已开启（{wp_idle}s）" if wp_idle > 0 else "默认关闭"
        checks.append(
            DoctorCheck(
                name="空闲壁纸",
                status="ok",
                summary=f"{wp_cnt}/8 张 · 自动切图{mode_s}",
            )
        )

    return checks


def check_launch_agent(
    *,
    plist_file: Optional[Path] = None,
    log_dir: Optional[Path] = None,
) -> DoctorCheck:
    pf = plist_file or launch_agent_path()
    ld = log_dir or DEFAULT_CACHE_DIR
    if not pf.exists():
        return DoctorCheck(
            name="后台定时任务",
            status="warn",
            summary="尚未安装 macOS launchd 后台定时推送",
            hint="如需后台自动刷屏，执行：moink install-agent --interval 120",
            details={"installed": False, "plist": str(pf)},
        )

    interval = None
    prog_args: List[str] = []
    try:
        with pf.open("rb") as f:
            data = plistlib.load(f)
        interval = data.get("StartInterval")
        prog_args = list(data.get("ProgramArguments", []))
    except Exception as exc:
        return DoctorCheck(
            name="后台定时任务",
            status="fail",
            summary=f"plist 文件损坏 ({pf}): {exc}",
            hint="重新安装：moink install-agent --interval 120",
        )

    loaded: Optional[bool] = None
    load_err: Optional[str] = None
    if sys.platform == "darwin":
        try:
            uid = os.getuid()
            res = subprocess.run(
                ["launchctl", "print", f"gui/{uid}/{AGENT_LABEL}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=3,
            )
            if res.returncode == 0:
                loaded = True
            elif _is_launchctl_not_loaded(res):
                loaded = False
            else:
                loaded = None
                load_err = (res.stderr or f"launchctl print exit {res.returncode}").strip()
        except subprocess.TimeoutExpired:
            loaded = None
            load_err = "launchctl print 超时"
        except Exception as exc:
            loaded = None
            load_err = str(exc)

    err_tail = _tail_lines(ld / "agent.err.log", max_lines=3)
    out_tail = _tail_lines(ld / "agent.log", max_lines=3)
    details: Dict[str, Any] = {
        "installed": True,
        "loaded": loaded,
        "interval_s": interval,
        "plist": str(pf),
        "args": prog_args,
        "recent_log": out_tail,
        "recent_err": err_tail,
    }
    if load_err:
        details["load_error"] = load_err

    if loaded is False:
        return DoctorCheck(
            name="后台定时任务",
            status="warn",
            summary=f"plist 已存在（间隔 {interval}s），但 launchd 未加载",
            hint="重新加载：moink install-agent --interval 120",
            details=details,
        )
    if loaded is None and sys.platform == "darwin":
        return DoctorCheck(
            name="后台定时任务",
            status="warn",
            summary=f"plist 已存在（间隔 {interval}s），但无法确认 launchd 加载状态（{load_err or '未知错误'}）",
            hint="可手动检查：launchctl print gui/$(id -u)/com.moink.usbpush",
            details=details,
        )
    if err_tail:
        return DoctorCheck(
            name="后台定时任务",
            status="warn",
            summary=f"运行中（每 {interval}s），但最近存在错误日志: {err_tail[-1]}",
            hint=f"查看完整日志：tail -n 30 {ld / 'agent.err.log'}",
            details=details,
        )
    last_ok = f" · 最近输出: {out_tail[-1]}" if out_tail else ""
    return DoctorCheck(
        name="后台定时任务",
        status="ok",
        summary=f"已安装并运行（每 {interval}s）{last_ok}",
        details=details,
    )


def run_doctor(
    *,
    offline: bool = False,
    scan_ble: bool = True,
    ble_timeout: float = 3.0,
    via: Optional[str] = None,
    port: Optional[str] = None,
    ble_addr: Optional[str] = None,
    ble_name: Optional[str] = None,
    client_factory: Optional[Callable[[], MoinkClient]] = None,
    plist_file: Optional[Path] = None,
    log_dir: Optional[Path] = None,
) -> List[DoctorCheck]:
    if not offline and not scan_ble and (via == "ble" or ble_addr or ble_name):
        raise MoinkTransportError("--no-ble 不能与 --via ble / --ble-addr / --ble-name 同时使用")

    checks: List[DoctorCheck] = [check_environment()]
    if not offline:
        checks.append(check_usb_ports())
        if scan_ble and via != "usb" and not port:
            checks.append(check_ble_scan(timeout=ble_timeout, ble_name=ble_name))
        # When --no-ble is set in auto mode, force USB-only handshake so BLE scanning is never triggered
        eff_via = "usb" if (not scan_ble and via in (None, "auto") and not port) else via
        checks.extend(
            check_device_handshake(
                via=eff_via,
                port=port,
                ble_addr=ble_addr,
                ble_name=ble_name,
                client_factory=client_factory,
            )
        )
    checks.append(check_launch_agent(plist_file=plist_file, log_dir=log_dir))
    return checks
