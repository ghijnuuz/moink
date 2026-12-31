"""One-shot environment, config, USB/BLE transport, firmware, and launchd service diagnostics (`moink doctor`)."""

from __future__ import annotations

import contextlib
import importlib
import shutil
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .base_client import MoinkBusyError, MoinkDeviceNotFoundError, MoinkTransportError
from .ble_transport import MoinkClient, create_moink_client, scan_ble_devices
from .carousel import DEFAULT_CONFIG_PATH, load_config
from .daemon import (
    DEFAULT_LOCK_FILE,
    SERVICE_LABEL,
    get_service_status,
    push_instance_lock,
)
from .providers.ai_quota import resolve_agy_bin, resolve_codex_bin
from .transport import ESP32C3_VID, list_usb_ports

HW_NAMES = {
    "fly": "飞线版",
    "fpc_old": "FPC 老排线",
    "fpc_new": "FPC 新排线",
    "fpc_dec": "FPC 12月改版",
    "board_old": "老整合板",
    "board_new": "新整合板",
}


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


def check_environment() -> DoctorCheck:
    missing: List[str] = []
    versions: Dict[str, str] = {"python": sys.version.split()[0]}
    for mod, pkg in (("PIL", "pillow"), ("serial", "pyserial"), ("bleak", "bleak")):
        try:
            m = importlib.import_module(mod)
            versions[pkg] = str(getattr(m, "__version__", "ok"))
        except Exception:
            missing.append(pkg)

    moink_bin = shutil.which("moink")
    versions["moink_bin"] = moink_bin or ""

    if sys.version_info < (3, 11):
        return DoctorCheck(
            name="运行环境",
            status="fail",
            summary=f"Python {versions['python']} 版本过低（需 >= 3.11 以支持标准库 tomllib）",
            hint="请使用 Python 3.11+ 重新创建虚拟环境：uv venv -p 3.11 .venv",
            details=versions,
        )
    if missing:
        return DoctorCheck(
            name="运行环境",
            status="fail",
            summary=f"缺少依赖: {', '.join(missing)}",
            hint="请在项目虚拟环境中安装依赖：uv pip install --python .venv/bin/python -e ./moink_cli",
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


def check_config(config_path: Optional[Path] = None) -> DoctorCheck:
    cfg_p = (config_path or DEFAULT_CONFIG_PATH).expanduser()
    if not cfg_p.exists():
        return DoctorCheck(
            name="轮播配置",
            status="warn",
            summary=f"尚未初始化配置文件 ({cfg_p})",
            hint="执行：moink page init --city 上海",
            details={"path": str(cfg_p), "exists": False},
        )
    try:
        cfg = load_config(cfg_p)
    except Exception as exc:
        return DoctorCheck(
            name="轮播配置",
            status="fail",
            summary=f"配置文件解析失败 ({cfg_p}): {exc}",
            hint="请检查 TOML 语法或执行 `moink page init --force` 重置",
            details={"path": str(cfg_p)},
        )
    pages = [str(p.get("id")) for p in cfg.get("pages", []) if isinstance(p, dict)]
    has_ai_page = any(
        isinstance(p, dict) and str(p.get("template") or "").strip().lower() == "ai_quota"
        for p in cfg.get("pages", [])
    )
    missing_bins: List[str] = []
    if has_ai_page:
        ai_cfg = cfg.get("ai_quota") if isinstance(cfg.get("ai_quota"), dict) else {}
        accounts = ai_cfg.get("accounts") if isinstance(ai_cfg.get("accounts"), list) else [
            {"source": "agy", "enabled": True},
            {"source": "codex", "enabled": True},
        ]
        for acc in accounts:
            if not isinstance(acc, dict) or not acc.get("enabled", True):
                continue
            src = str(acc.get("source") or "").strip().lower()
            if src in ("agy", "agy_cli", "antigravity") and not resolve_agy_bin(ai_cfg.get("agy_cmd")):
                if "agy" not in missing_bins:
                    missing_bins.append("agy")
            elif src in ("codex", "codex_cli") and not resolve_codex_bin(ai_cfg.get("codex_cmd")):
                if "codex" not in missing_bins:
                    missing_bins.append("codex")
    if missing_bins:
        return DoctorCheck(
            name="轮播配置",
            status="warn",
            summary=f"已加载 {len(pages)} 个页面 ({', '.join(pages)})，但未找到 AI 额度命令: {', '.join(missing_bins)}",
            hint="如已安装在自定义路径（如 nvm/fnm），请在 config.toml [ai_quota] 中显式配置 agy_cmd / codex_cmd",
            details={"path": str(cfg_p), "pages": pages, "missing_ai_bins": missing_bins},
        )
    return DoctorCheck(
        name="轮播配置",
        status="ok",
        summary=f"已加载 {len(pages)} 个页面 ({', '.join(pages)}) · {cfg_p}",
        details={"path": str(cfg_p), "pages": pages},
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

    hw = info.get("hw")
    preset = info.get("preset")
    panel = info.get("panel")
    if hw:
        hw_label = HW_NAMES.get(hw, hw)
        if panel == "A1":
            checks.append(
                DoctorCheck(
                    name="硬件配置",
                    status="ok",
                    summary=f"{hw_label} ({hw}) + A1 屏",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    name="硬件配置",
                    status="warn",
                    summary=f"{hw_label} ({hw}) · 当前 panel={panel}（非 A1 屏默认档）",
                    hint="如为 A1 屏，执行：moink device setup --panel A1",
                )
            )
    elif preset == "2" and panel == "A1":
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
                hint="如为 V1.0 整合板 + A1 屏，执行：moink device setup --preset board --panel A1 --reboot",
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
                hint="检查屏幕排线接触及引脚预设，可尝试 moink device clear --cycles 1 --wait 测试刷屏",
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


def check_service(
    *,
    plist_file: Optional[Path] = None,
    log_dir: Optional[Path] = None,
) -> DoctorCheck:
    st = get_service_status(plist_file=plist_file, log_dir=log_dir)
    if not st.get("installed"):
        if st.get("legacy_plist"):
            return DoctorCheck(
                name="后台服务",
                status="warn",
                summary=f"检测到旧版遗留后台服务 ({st['legacy_plist']})",
                hint="请执行 `moink service start` 自动清理旧服务并启动新版，或 `moink service stop` 卸载",
                details=st,
            )
        return DoctorCheck(
            name="后台服务",
            status="warn",
            summary="尚未启动 macOS launchd 后台定时推送服务",
            hint="如需后台自动轮播，执行：moink service start",
            details=st,
        )
    if st.get("corrupt"):
        return DoctorCheck(
            name="后台服务",
            status="fail",
            summary=f"plist 文件损坏 ({st.get('plist')}): {st.get('error')}",
            hint="重新启动：moink service start",
        )

    interval = st.get("interval_s")
    loaded = st.get("loaded")
    load_err = st.get("load_error")
    err_tail = st.get("recent_err") or []
    out_tail = st.get("recent_log") or []

    if loaded is False:
        return DoctorCheck(
            name="后台服务",
            status="warn",
            summary=f"plist 已存在（间隔 {interval}s），但 launchd 未加载",
            hint="重新启动：moink service start",
            details=st,
        )
    if loaded is None and sys.platform == "darwin":
        return DoctorCheck(
            name="后台服务",
            status="warn",
            summary=f"plist 已存在（间隔 {interval}s），但无法确认 launchd 加载状态（{load_err or '未知错误'}）",
            hint=f"可手动检查：launchctl print gui/$(id -u)/{SERVICE_LABEL}",
            details=st,
        )
    if st.get("legacy_args"):
        return DoctorCheck(
            name="后台服务",
            status="warn",
            summary="检测到旧版后台服务配置（参数与当前 CLI 不兼容）",
            hint="请重新执行：moink service start",
            details=st,
        )
    if err_tail:
        return DoctorCheck(
            name="后台服务",
            status="warn",
            summary=f"运行中（每 {interval}s），但最近存在错误日志: {err_tail[-1]}",
            hint="查看错误日志：moink service logs --err",
            details=st,
        )
    last_ok = f" · 最近输出: {out_tail[-1]}" if out_tail else ""
    return DoctorCheck(
        name="后台服务",
        status="ok",
        summary=f"已启动并运行（每 {interval}s）{last_ok}",
        details=st,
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
    config_path: Optional[Path] = None,
    client_factory: Optional[Callable[[], MoinkClient]] = None,
    plist_file: Optional[Path] = None,
    log_dir: Optional[Path] = None,
) -> List[DoctorCheck]:
    if not offline and not scan_ble and (via == "ble" or ble_addr or ble_name):
        raise MoinkTransportError("--no-ble 不能与 --via ble / --ble-addr / --ble-name 同时使用")

    checks: List[DoctorCheck] = [
        check_environment(),
        check_config(config_path),
    ]
    if not offline:
        checks.append(check_usb_ports())
        if scan_ble and via != "usb" and not port:
            checks.append(check_ble_scan(timeout=ble_timeout, ble_name=ble_name))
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
    checks.append(check_service(plist_file=plist_file, log_dir=log_dir))
    return checks
