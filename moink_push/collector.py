"""macOS system & application metrics collector with pluggable custom widgets.

Collects real-time macOS host, CPU, memory, APFS disk, battery/power, network,
frontmost application (via `lsappinfo`, no Accessibility/Automation prompt),
and top processes. Supports extending with external JSON files, shell commands,
or Python collector hooks.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import psutil

WEEKDAY_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


@dataclass
class ProcessEntry:
    name: str
    cpu_pct: float
    mem_mb: float


@dataclass
class CustomWidget:
    title: str
    value: str
    sub: str = ""
    accent: str = "black"  # "black" | "yellow" | "red"


@dataclass
class MacSnapshot:
    timestamp: datetime
    hostname: str
    chip: str
    uptime_s: int

    cpu_pct: float
    cpu_cores: int
    load_1m: float
    load_5m: float
    load_15m: float

    mem_pct: float
    mem_used_gb: float
    mem_total_gb: float
    swap_used_gb: float

    disk_pct: float
    disk_used_gb: float
    disk_total_gb: float
    disk_free_gb: float

    has_battery: bool
    battery_pct: Optional[int] = None
    battery_plugged: bool = True
    battery_secs_left: Optional[int] = None
    power_label: str = "AC 电源"

    net_iface: str = ""
    net_ip: str = ""
    net_rx_bps: float = 0.0
    net_tx_bps: float = 0.0

    front_app: str = ""
    top_procs: List[ProcessEntry] = field(default_factory=list)

    # Extensible user/app info slots
    widgets: List[CustomWidget] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    subtitle: str = ""


CollectorHook = Callable[[MacSnapshot], None]


def _run_quick(cmd: List[str], timeout: float = 1.0) -> str:
    try:
        out = subprocess.check_output(
            cmd, stderr=subprocess.DEVNULL, text=True, timeout=timeout
        )
        return out.strip()
    except Exception:
        return ""


def _detect_chip() -> str:
    brand = _run_quick(["sysctl", "-n", "machdep.cpu.brand_string"])
    if brand:
        # Shorten verbose Intel names, keep "Apple M4" / "Apple M3 Pro" as-is
        brand = re.sub(r"\(R\)|\(TM\)|CPU @.*$", "", brand).strip()
        return brand[:26]
    model = _run_quick(["sysctl", "-n", "hw.model"])
    return model or "macOS"


def _detect_front_app() -> str:
    """Get frontmost macOS GUI app via lsappinfo (instant, no TCC prompt)."""
    asn = _run_quick(["lsappinfo", "front"], timeout=0.6)
    if not asn:
        return ""
    info = _run_quick(["lsappinfo", "info", "-only", "name", asn], timeout=0.6)
    m = re.search(r'"LSDisplayName"\s*=\s*"([^"]+)"', info)
    if m:
        return m.group(1)
    return ""


def _detect_primary_ip() -> Tuple[str, str]:
    """Return (interface_name, ipv4_address), preferring physical en* over VPN utun*."""
    # Prefer active physical LAN/Wi-Fi interfaces (en0..en6) so VPN/proxy TUNs
    # like utun7 (198.18.0.1) don't mask the real LAN address.
    for cand in ("en0", "en1", "en2", "en3", "en4", "en5", "en6"):
        ip = _run_quick(["ipconfig", "getifaddr", cand], timeout=0.4)
        if ip and not ip.startswith("169.254."):
            return cand, ip

    iface = ""
    route = _run_quick(["route", "-n", "get", "default"], timeout=0.6)
    m = re.search(r"interface:\s+(\S+)", route)
    if m:
        iface = m.group(1)

    if iface:
        ip = _run_quick(["ipconfig", "getifaddr", iface], timeout=0.5)
        if ip:
            return iface, ip

    # Fallback via UDP connect trick (doesn't transmit packets)
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.2)
        s.connect(("192.0.2.1", 80))
        ip = s.getsockname()[0]
        s.close()
        return iface or "net", ip
    except Exception:
        return iface, "离线"


def _collect_disk() -> Tuple[float, float, float, float]:
    """Return (pct, used_gb, total_gb, free_gb) matching macOS APFS Data volume."""
    target = "/System/Volumes/Data" if os.path.exists("/System/Volumes/Data") else "/"
    du = psutil.disk_usage(target)
    total_gb = du.total / 1e9
    free_gb = du.free / 1e9
    used_gb = max(0.0, total_gb - free_gb)
    pct = (used_gb / total_gb * 100.0) if total_gb > 0 else 0.0
    return pct, used_gb, total_gb, free_gb


def _collect_battery() -> Tuple[bool, Optional[int], bool, Optional[int], str]:
    """Return (has_battery, pct, plugged, secs_left, label)."""
    bat = None
    try:
        bat = psutil.sensors_battery()
    except Exception:
        bat = None

    if bat is not None:
        pct = int(round(bat.percent))
        plugged = bool(bat.power_plugged)
        secs = None if bat.secsleft in (None, psutil.POWER_TIME_UNLIMITED, psutil.POWER_TIME_UNKNOWN) else int(bat.secsleft)
        if plugged:
            label = "已充满" if pct >= 99 else "充电中"
        elif secs and secs > 0:
            h, m = divmod(secs // 60, 60)
            label = f"剩 {h}h{m:02d}m" if h else f"剩 {m}m"
        else:
            label = "电池供电"
        return True, pct, plugged, secs, label

    # Fallback check pmset -g batt (desktop Macs report AC Power without battery)
    pm = _run_quick(["pmset", "-g", "batt"], timeout=0.6)
    m = re.search(r"(\d+)%;\s*([^;]+);", pm)
    if m:
        pct = int(m.group(1))
        state = m.group(2).strip().lower()
        plugged = "discharging" not in state
        label = "充电中" if "charging" in state and "discharging" not in state else ("已充满" if "charged" in state else "电池供电")
        return True, pct, plugged, None, label

    return False, None, True, None, "AC 交流供电"


def _normalize_proc_name(name: str) -> str:
    """Group macOS Helper/Renderer/GPU subprocesses under their parent app name."""
    cleaned = re.sub(r"\s+Helper(\s*\([^)]*\))?$", "", name).strip()
    cleaned = re.sub(r"\s+\((Renderer|GPU|Plugin|Utility)\)$", "", cleaned).strip()
    return cleaned or name


def _collect_top_processes(limit: int = 4) -> List[ProcessEntry]:
    """Return top apps/processes sorted by memory & CPU activity."""
    procs: List[ProcessEntry] = []
    for p in psutil.process_iter(["name", "cpu_percent", "memory_info"]):
        try:
            info = p.info
            raw_name = (info.get("name") or "").strip()
            if not raw_name or raw_name in ("kernel_task", "WindowServer", "idle"):
                continue
            name = _normalize_proc_name(raw_name)
            cpu = float(info.get("cpu_percent") or 0.0)
            mi = info.get("memory_info")
            mem_mb = (mi.rss / (1024 * 1024)) if mi else 0.0
            if mem_mb < 20.0 and cpu < 1.0:
                continue
            procs.append(ProcessEntry(name=name, cpu_pct=cpu, mem_mb=mem_mb))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    # Merge same-named helper processes (e.g. Chrome/Electron/Python workers)
    merged: Dict[str, ProcessEntry] = {}
    for e in procs:
        key = e.name
        if key in merged:
            merged[key].cpu_pct += e.cpu_pct
            merged[key].mem_mb += e.mem_mb
        else:
            merged[key] = ProcessEntry(name=e.name, cpu_pct=e.cpu_pct, mem_mb=e.mem_mb)

    ranked = sorted(merged.values(), key=lambda x: (x.cpu_pct * 20.0 + x.mem_mb), reverse=True)
    return ranked[:limit]


def _apply_custom_payload(snap: MacSnapshot, payload: Dict[str, Any]) -> None:
    """Merge a custom JSON dict into MacSnapshot (widgets, notes, subtitle)."""
    if not isinstance(payload, dict):
        return
    if isinstance(payload.get("subtitle"), str):
        snap.subtitle = payload["subtitle"].strip()
    if isinstance(payload.get("front_app"), str) and payload["front_app"].strip():
        snap.front_app = payload["front_app"].strip()
    if isinstance(payload.get("widgets"), list):
        for item in payload["widgets"]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title", "")).strip()
            value = str(item.get("value", "")).strip()
            if not title and not value:
                continue
            snap.widgets.append(
                CustomWidget(
                    title=title,
                    value=value,
                    sub=str(item.get("sub", "")).strip(),
                    accent=str(item.get("accent", "black")).strip().lower(),
                )
            )
    if isinstance(payload.get("notes"), list):
        for line in payload["notes"]:
            s = str(line).strip()
            if s:
                snap.notes.append(s)


def collect_mac_snapshot(
    sample_secs: float = 0.35,
    custom_json_path: Optional[str] = None,
    custom_cmd: Optional[str] = None,
    hooks: Optional[List[CollectorHook]] = None,
) -> MacSnapshot:
    """Collect a full snapshot of the current Mac + optional custom app widgets."""
    # Sample CPU and network throughput together over `sample_secs`
    net0 = psutil.net_io_counters()
    t0 = time.monotonic()
    # Prime per-process cpu_percent alongside system cpu_percent
    for p in psutil.process_iter([]):
        try:
            p.cpu_percent(None)
        except Exception:
            pass
    cpu_pct = psutil.cpu_percent(interval=max(0.1, sample_secs))
    dt = max(0.05, time.monotonic() - t0)
    net1 = psutil.net_io_counters()

    rx_bps = max(0.0, (net1.bytes_recv - net0.bytes_recv) / dt)
    tx_bps = max(0.0, (net1.bytes_sent - net0.bytes_sent) / dt)

    try:
        l1, l5, l15 = os.getloadavg()
    except OSError:
        l1 = l5 = l15 = 0.0

    vm = psutil.virtual_memory()
    sw = psutil.swap_memory()
    # macOS "used" feels closest to (total - available) rather than raw wired+active
    mem_used_gb = (vm.total - vm.available) / (1024 ** 3)
    mem_total_gb = vm.total / (1024 ** 3)
    mem_pct = vm.percent
    swap_used_gb = sw.used / (1024 ** 3)

    disk_pct, disk_used_gb, disk_total_gb, disk_free_gb = _collect_disk()
    has_bat, bat_pct, bat_plugged, bat_secs, pwr_label = _collect_battery()
    net_iface, net_ip = _detect_primary_ip()

    now = datetime.now()
    uptime_s = max(0, int(time.time() - psutil.boot_time()))
    hostname = socket.gethostname().removesuffix(".local")

    snap = MacSnapshot(
        timestamp=now,
        hostname=hostname,
        chip=_detect_chip(),
        uptime_s=uptime_s,
        cpu_pct=cpu_pct,
        cpu_cores=psutil.cpu_count(logical=True) or 1,
        load_1m=l1,
        load_5m=l5,
        load_15m=l15,
        mem_pct=mem_pct,
        mem_used_gb=mem_used_gb,
        mem_total_gb=mem_total_gb,
        swap_used_gb=swap_used_gb,
        disk_pct=disk_pct,
        disk_used_gb=disk_used_gb,
        disk_total_gb=disk_total_gb,
        disk_free_gb=disk_free_gb,
        has_battery=has_bat,
        battery_pct=bat_pct,
        battery_plugged=bat_plugged,
        battery_secs_left=bat_secs,
        power_label=pwr_label,
        net_iface=net_iface,
        net_ip=net_ip,
        net_rx_bps=rx_bps,
        net_tx_bps=tx_bps,
        front_app=_detect_front_app(),
        top_procs=_collect_top_processes(limit=4),
    )

    if custom_json_path:
        p = Path(custom_json_path).expanduser()
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                _apply_custom_payload(snap, data)
            except Exception as exc:
                snap.notes.append(f"JSON 读取失败: {exc}")

    if custom_cmd:
        try:
            raw = subprocess.check_output(
                custom_cmd, shell=True, stderr=subprocess.DEVNULL, text=True, timeout=5.0
            ).strip()
            if raw:
                if raw.startswith("{"):
                    _apply_custom_payload(snap, json.loads(raw))
                else:
                    for ln in raw.splitlines()[:4]:
                        if ln.strip():
                            snap.notes.append(ln.strip())
        except Exception as exc:
            snap.notes.append(f"自定义命令异常: {exc}")

    if hooks:
        for fn in hooks:
            fn(snap)

    return snap


def format_rate(bps: float) -> str:
    """Human-readable bytes/sec string."""
    if bps >= 1024 * 1024:
        return f"{bps / (1024 * 1024):.1f} MB/s"
    if bps >= 1024:
        return f"{bps / 1024:.0f} KB/s"
    return f"{bps:.0f} B/s"


def format_uptime(secs: int) -> str:
    days, rem = divmod(max(0, secs), 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"{days}天 {hours}时"
    if hours > 0:
        return f"{hours}时 {mins}分"
    return f"{mins}分"
