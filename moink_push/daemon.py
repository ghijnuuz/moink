"""Periodic push scheduler, firmware-tag deduplication, single-instance lock, and launchd helper."""

from __future__ import annotations

import contextlib
import os
import plistlib
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Dict, Iterator, Optional

from PIL import Image

from .base_client import (
    MoinkBusyError,
    MoinkDeviceNotFoundError,
    MoinkTransportError,
    is_valid_device_id,
)
from .ble_transport import MoinkClient, create_moink_client, validate_transport_args
from .protocol import encode_image_to_frame, frame_payload_sha256, frame_tag64_hex

AGENT_LABEL = "com.moink.usbpush"
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "moink-push"
DEFAULT_LOCK_FILE = DEFAULT_CACHE_DIR / "push.lock"


@contextlib.contextmanager
def push_instance_lock(lock_file: Path = DEFAULT_LOCK_FILE) -> Iterator[None]:
    """Acquire a non-blocking exclusive file lock to prevent overlapping device operations."""
    if os.name == "nt":
        yield
        return
    import fcntl

    lock_file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except BlockingIOError as exc:
            raise MoinkBusyError("另一推图/设备操作进程正在运行，跳过本轮避免通道冲突") from exc
        yield
    finally:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _device_label(client: MoinkClient) -> str:
    dev_id = getattr(client, "device_id", None)
    if is_valid_device_id(dev_id):
        return f"dev:{dev_id}"
    ep = getattr(client, "port", None)
    if ep:
        s = str(ep)
        return s if s.startswith(("ble:", "usb:", "dev:")) else f"usb:{s}"
    return "device"


def _status_is_healthy_dashboard(info: Dict[str, str]) -> bool:
    """True iff device is idle (disp=0) and explicitly confirms live dashboard (wp_act=0, disp_err=0, live=1)."""
    return (
        info.get("disp") == "0"
        and info.get("wp_act") == "0"
        and info.get("disp_err", "0") in ("", "0")
        and info.get("live") == "1"
    )


def push_image_once(
    img: Image.Image,
    *,
    via: Optional[str] = None,
    port: Optional[str] = None,
    ble_addr: Optional[str] = None,
    ble_name: Optional[str] = None,
    dither: str = "none",
    panel: int = 1,
    skip_unchanged: bool = True,
    keepalive_if_skipped: bool = False,
    force: bool = False,
    wait_done: bool = False,
    dry_run: bool = False,
    lock_file: Optional[Path] = None,
    client_factory: Optional[Callable[[], MoinkClient]] = None,
) -> dict:
    """Encode an image and push to MoInk (auto: USB first, BLE fallback), skipping via device tag."""
    frame = encode_image_to_frame(img, dither=dither, panel=panel)
    digest = frame_payload_sha256(frame)
    frame_tag = frame_tag64_hex(frame)

    if dry_run:
        return {"action": "dry_run", "bytes": len(frame), "sha256": digest, "tag": frame_tag}

    lock_cm = push_instance_lock(lock_file) if lock_file is not None else contextlib.nullcontext()
    with lock_cm:
        return _push_frame_locked(
            frame,
            digest,
            frame_tag,
            via=via,
            port=port,
            ble_addr=ble_addr,
            ble_name=ble_name,
            skip_unchanged=skip_unchanged,
            keepalive_if_skipped=keepalive_if_skipped,
            force=force,
            wait_done=wait_done,
            client_factory=client_factory,
        )


def _push_frame_locked(
    frame: bytes,
    digest: str,
    frame_tag: str,
    *,
    via: Optional[str],
    port: Optional[str],
    ble_addr: Optional[str],
    ble_name: Optional[str],
    skip_unchanged: bool,
    keepalive_if_skipped: bool,
    force: bool,
    wait_done: bool,
    client_factory: Optional[Callable[[], MoinkClient]],
) -> dict:
    client = (
        client_factory()
        if client_factory
        else create_moink_client(via=via, port=port, ble_addr=ble_addr, ble_name=ble_name)
    )
    want_skip = bool(skip_unchanged and not force)

    with client:
        if want_skip:
            # Single status/keepalive RTT using transport native timeout (30s BLE pairing, 2s USB).
            # Firmware-reported 64-bit `tag` is the sole authoritative dedup source of truth.
            status_info: Optional[Dict[str, str]] = None
            try:
                status_info = client.ping(keepalive=keepalive_if_skipped)
            except Exception:
                if keepalive_if_skipped:
                    try:
                        status_info = client.ping(keepalive=False)
                    except Exception:
                        status_info = None
                else:
                    status_info = None

            if (
                status_info is not None
                and _status_is_healthy_dashboard(status_info)
                and status_info.get("tag", "").upper() == frame_tag
            ):
                return {
                    "action": "skipped",
                    "reason": "unchanged_keepalive" if keepalive_if_skipped else "unchanged",
                    "sha256": digest,
                    "tag": frame_tag,
                    "device": _device_label(client),
                    "endpoint": getattr(client, "port", None),
                }

        rep = client.push_frame(frame, wait_done=wait_done)
        endpoint = getattr(client, "port", None)
        dev_label = _device_label(client)

    return {
        "action": "pushed",
        "bytes": len(frame),
        "sha256": digest,
        "tag": frame_tag,
        "endpoint": endpoint,
        "device": dev_label,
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
    keepalive: bool = False,
    wait_done: bool = False,
    max_ticks: Optional[int] = None,
    lock_file: Optional[Path] = None,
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
                keepalive_if_skipped=keepalive,
                wait_done=wait_done,
                lock_file=lock_file,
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
            log_fn(f"[{time.strftime('%H:%M:%S')}] 设备忙，等待下次: {exc}")
        except (MoinkTransportError, OSError, TimeoutError) as exc:
            log_fn(f"[{time.strftime('%H:%M:%S')}] 传输异常，下轮自动重试: {exc}")
        except KeyboardInterrupt:
            log_fn("\n已停止监控推送。")
            return 0
        except Exception as exc:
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


def _is_launchctl_not_loaded(res: subprocess.CompletedProcess) -> bool:
    """Strictly match service-not-found (rc 3/113) while EXCLUDING domain errors (rc 112)."""
    stderr = (res.stderr or "").lower()
    if res.returncode == 112 or "could not find domain" in stderr:
        return False
    return res.returncode in (3, 113) or any(
        tok in stderr for tok in ("could not find service", "service not loaded", "no such process")
    )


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
    keepalive: bool = False,
    project_dir: Optional[Path] = None,
) -> Path:
    """Install a macOS LaunchAgent that pushes Mac status periodically in the background."""
    via = validate_transport_args(via=via, port=port, ble_addr=ble_addr, ble_name=ble_name)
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
    if keepalive:
        prog_args.append("--keepalive")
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
    uid = os.getuid()

    try:
        bo = subprocess.run(
            ["launchctl", "bootout", f"gui/{uid}/{AGENT_LABEL}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if bo.returncode != 0 and not _is_launchctl_not_loaded(bo):
            detail = (bo.stderr or bo.stdout or f"exit {bo.returncode}").strip()
            raise MoinkTransportError(f"卸载旧 launchd 任务失败（保留原 plist 未修改）: {detail}")

        _atomic_write_bytes(plist_file, plistlib.dumps(plist_data))

        res = subprocess.run(
            ["launchctl", "bootstrap", f"gui/{uid}", str(plist_file)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
            raise MoinkTransportError(f"加载 launchd 后台任务失败: {detail}")
    except MoinkTransportError:
        raise
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise MoinkTransportError(f"执行 launchctl 失败: {exc}") from exc
    return plist_file


def uninstall_launch_agent() -> bool:
    """Unload and remove the macOS LaunchAgent, surfacing real launchctl errors."""
    plist_file = launch_agent_path()
    uid = os.getuid()
    try:
        res = subprocess.run(
            ["launchctl", "bootout", f"gui/{uid}/{AGENT_LABEL}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise MoinkTransportError(f"卸载 launchd 后台任务失败（未删除 plist）: {exc}") from exc

    if res.returncode != 0 and not _is_launchctl_not_loaded(res):
        detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        raise MoinkTransportError(f"卸载 launchd 后台任务失败（保留 plist 未删除）: {detail}")

    if plist_file.exists():
        plist_file.unlink()
        return True
    return res.returncode == 0
