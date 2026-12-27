"""Periodic push scheduler, per-device change detection cache, and macOS launchd helper."""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Dict, Optional

from PIL import Image

from .ble_transport import MoinkClient, _load_last_ble, create_moink_client
from .protocol import encode_image_to_frame, frame_payload_sha256
from .transport import (
    MoinkBusyError,
    MoinkDeviceNotFoundError,
    MoinkTransportError,
)

AGENT_LABEL = "com.moink.usbpush"
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "moink-push"
LAST_STATE_FILE = DEFAULT_CACHE_DIR / "last_push.json"


def _load_cache_map(cache_file: Path = LAST_STATE_FILE) -> Dict[str, Dict[str, object]]:
    try:
        if not cache_file.exists():
            return {}
        data = json.loads(cache_file.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("devices"), dict):
            return {
                str(k): v for k, v in data["devices"].items() if isinstance(v, dict)
            }
        # Legacy single-device format migration: do not conflate with named devices
        if isinstance(data, dict) and isinstance(data.get("sha256"), str):
            return {"default": {"sha256": data["sha256"], "ts": data.get("ts", 0)}}
    except Exception:
        pass
    return {}


def _save_cache_map(
    devices: Dict[str, Dict[str, object]], cache_file: Path = LAST_STATE_FILE
) -> None:
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(
            json.dumps({"devices": devices}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass


def _load_last_hash(
    device_key: str, cache_file: Path = LAST_STATE_FILE
) -> Optional[str]:
    entry = _load_cache_map(cache_file).get(device_key)
    if entry and isinstance(entry.get("sha256"), str):
        return str(entry["sha256"])
    return None


def _save_last_hash(
    device_key: str, sha256: str, cache_file: Path = LAST_STATE_FILE
) -> None:
    devices = _load_cache_map(cache_file)
    devices[device_key] = {"sha256": sha256, "ts": int(time.time())}
    _save_cache_map(devices, cache_file)


def invalidate_push_cache(
    device_key: Optional[str] = None, cache_file: Path = LAST_STATE_FILE
) -> None:
    """Invalidate cached last-pushed hash for one device (or all devices if None).

    Called after `clear` so the next `--skip-unchanged` push repaints the screen.
    """
    if not cache_file.exists():
        return
    if device_key is None:
        _save_cache_map({}, cache_file)
        return
    devices = _load_cache_map(cache_file)
    candidates = {device_key}
    if device_key.startswith("usb:"):
        candidates.add(device_key[4:])
    elif not device_key.startswith("ble:"):
        candidates.add(f"usb:{device_key}")
    removed = False
    for k in list(devices.keys()):
        if k in candidates:
            del devices[k]
            removed = True
    if removed:
        _save_cache_map(devices, cache_file)


def _client_device_key(client: MoinkClient, explicit_key: Optional[str] = None) -> str:
    if explicit_key:
        return explicit_key
    ep = getattr(client, "port", None)
    if ep:
        if str(ep).startswith("ble:"):
            return str(ep)
        return f"usb:{ep}"
    ser = getattr(client, "_ser", None)
    if ser is not None:
        return f"stream:{id(ser)}"
    return f"client:{id(client)}"


def _pre_open_device_key(
    *,
    via: Optional[str],
    port: Optional[str],
    ble_addr: Optional[str],
    ble_name: Optional[str],
    device_key: Optional[str],
) -> Optional[str]:
    """Compute a stable device key before opening BLE (avoids scanning when unchanged)."""
    if device_key:
        return device_key
    if port:
        return f"usb:{port}"
    if ble_addr:
        return f"ble:{ble_addr}"
    if ble_name:
        return f"ble:{ble_name}"
    mode = (via or os.environ.get("MOINK_VIA") or "auto").strip().lower()
    if mode == "ble":
        cached = _load_last_ble()
        if cached and (cached.get("name") or cached.get("address")):
            return f"ble:{cached.get('name') or cached.get('address')}"
    return None


def push_image_once(
    img: Image.Image,
    *,
    via: Optional[str] = None,
    port: Optional[str] = None,
    ble_addr: Optional[str] = None,
    ble_name: Optional[str] = None,
    device_key: Optional[str] = None,
    dither: str = "none",
    panel: int = 1,
    skip_unchanged: bool = True,
    force: bool = False,
    wait_done: bool = False,
    dry_run: bool = False,
    cache_file: Path = LAST_STATE_FILE,
    client_factory: Optional[Callable[[], MoinkClient]] = None,
) -> dict:
    """Encode an image and push to MoInk (auto: USB first, BLE fallback), skipping identical frames per device."""
    frame = encode_image_to_frame(img, dither=dither, panel=panel)
    digest = frame_payload_sha256(frame)

    if dry_run:
        return {"action": "dry_run", "bytes": len(frame), "sha256": digest}

    # Fast-path cache check if we already know the explicit target key without creating a client
    pre_key = None if client_factory else _pre_open_device_key(
        via=via, port=port, ble_addr=ble_addr, ble_name=ble_name, device_key=device_key
    )
    if pre_key and skip_unchanged and not force:
        if _load_last_hash(pre_key, cache_file) == digest:
            return {"action": "skipped", "reason": "unchanged", "sha256": digest, "device": pre_key}

    client = (
        client_factory()
        if client_factory
        else create_moink_client(via=via, port=port, ble_addr=ble_addr, ble_name=ble_name)
    )

    # Check device-scoped cache before opening transport (covers multi-device USB / custom factories)
    eff_key = pre_key or _client_device_key(client, explicit_key=device_key)
    if skip_unchanged and not force:
        if _load_last_hash(eff_key, cache_file) == digest:
            return {"action": "skipped", "reason": "unchanged", "sha256": digest, "device": eff_key}

    with client:
        # After open, BLE client resolves its real target label (e.g. ble:MoInk-A1B2)
        resolved_key = _client_device_key(client, explicit_key=device_key)
        if resolved_key != eff_key and skip_unchanged and not force:
            if _load_last_hash(resolved_key, cache_file) == digest:
                return {
                    "action": "skipped",
                    "reason": "unchanged",
                    "sha256": digest,
                    "device": resolved_key,
                }
        rep = client.push_frame(frame, wait_done=wait_done)
        endpoint = getattr(client, "port", None)
        final_key = resolved_key

    _save_last_hash(final_key, digest, cache_file)
    if pre_key and pre_key != final_key:
        _save_last_hash(pre_key, digest, cache_file)
    return {
        "action": "pushed",
        "bytes": len(frame),
        "sha256": digest,
        "endpoint": endpoint,
        "device": final_key,
        "reply": rep,
    }


def run_watch_loop(
    render_fn: Callable[[], Image.Image],
    *,
    interval_s: int = 120,
    via: Optional[str] = None,
    port: Optional[str] = None,
    ble_addr: Optional[str] = None,
    ble_name: Optional[str] = None,
    dither: str = "none",
    panel: int = 1,
    skip_unchanged: bool = True,
    wait_done: bool = False,
    max_ticks: Optional[int] = None,
    cache_file: Path = LAST_STATE_FILE,
    client_factory: Optional[Callable[[], MoinkClient]] = None,
    log_fn: Callable[[str], None] = print,
) -> int:
    """Foreground loop that renders and pushes every `interval_s` seconds."""
    ticks = 0
    while True:
        ticks += 1
        t0 = time.monotonic()
        try:
            img = render_fn()
            res = push_image_once(
                img,
                via=via,
                port=port,
                ble_addr=ble_addr,
                ble_name=ble_name,
                dither=dither,
                panel=panel,
                skip_unchanged=skip_unchanged,
                wait_done=wait_done,
                cache_file=cache_file,
                client_factory=client_factory,
            )
            if res["action"] == "skipped":
                log_fn(f"[{time.strftime('%H:%M:%S')}] 画面无变化，跳过刷屏 ({res['sha256'][:8]})")
            else:
                ep = f" via {res['endpoint']}" if res.get("endpoint") else ""
                log_fn(f"[{time.strftime('%H:%M:%S')}] 已推送 {res['bytes']} B{ep} ({res['sha256'][:8]})")
        except MoinkDeviceNotFoundError as exc:
            log_fn(f"[{time.strftime('%H:%M:%S')}] 设备未连接，等待下次检测: {exc}")
        except MoinkBusyError as exc:
            log_fn(f"[{time.strftime('%H:%M:%S')}] 设备刷屏中，等待下次: {exc}")
        except (MoinkTransportError, OSError, TimeoutError) as exc:
            log_fn(f"[{time.strftime('%H:%M:%S')}] 传输异常，下轮自动重试: {exc}")
        except KeyboardInterrupt:
            log_fn("\n已停止监控推送。")
            return 0
        except Exception as exc:
            # Guard against unexpected third-party driver errors (SerialException / BleakError)
            log_fn(f"[{time.strftime('%H:%M:%S')}] 推图异常（下轮重试）: {type(exc).__name__}: {exc}")

        if max_ticks is not None and ticks >= max_ticks:
            return 0

        elapsed = time.monotonic() - t0
        sleep_s = max(1.0, interval_s - elapsed)
        try:
            time.sleep(sleep_s)
        except KeyboardInterrupt:
            log_fn("\n已停止监控推送。")
            return 0


def launch_agent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"


def install_launch_agent(
    *,
    interval_s: int = 120,
    via: str = "auto",
    port: Optional[str] = None,
    ble_addr: Optional[str] = None,
    ble_name: Optional[str] = None,
    landscape: bool = False,
    custom_json: Optional[str] = None,
    custom_cmd: Optional[str] = None,
    project_dir: Optional[Path] = None,
) -> Path:
    """Install a macOS LaunchAgent that pushes Mac status periodically in the background."""
    repo_root = (project_dir or Path(__file__).resolve().parent.parent).resolve()
    py = sys.executable

    prog_args = [
        py,
        "-m",
        "moink_push",
        "push",
        "--via",
        via,
        "--skip-unchanged",
        "--quiet-offline",
    ]
    if port:
        prog_args.extend(["--port", port])
    if ble_addr:
        prog_args.extend(["--ble-addr", ble_addr])
    if ble_name:
        prog_args.extend(["--ble-name", ble_name])
    if landscape:
        prog_args.append("--landscape")
    if custom_json:
        prog_args.extend(["--custom-json", str(Path(custom_json).expanduser().resolve())])
    if custom_cmd:
        prog_args.extend(["--custom-cmd", custom_cmd])

    log_dir = DEFAULT_CACHE_DIR
    log_dir.mkdir(parents=True, exist_ok=True)
    plist_data = {
        "Label": AGENT_LABEL,
        "ProgramArguments": prog_args,
        "WorkingDirectory": str(repo_root),
        "EnvironmentVariables": {
            "PYTHONPATH": str(repo_root),
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        },
        "StartInterval": max(30, int(interval_s)),
        "RunAtLoad": True,
        "StandardOutPath": str(log_dir / "agent.log"),
        "StandardErrorPath": str(log_dir / "agent.err.log"),
    }

    plist_file = launch_agent_path()
    plist_file.parent.mkdir(parents=True, exist_ok=True)
    with plist_file.open("wb") as f:
        plistlib.dump(plist_data, f)

    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{AGENT_LABEL}"], stderr=subprocess.DEVNULL)
    subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist_file)], check=True)
    return plist_file


def uninstall_launch_agent() -> bool:
    """Unload and remove the macOS LaunchAgent."""
    plist_file = launch_agent_path()
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{AGENT_LABEL}"], stderr=subprocess.DEVNULL)
    if plist_file.exists():
        plist_file.unlink()
        return True
    return False
