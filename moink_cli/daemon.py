"""Frame push helper, firmware-tag deduplication, single-instance lock, and macOS launchd service."""

from __future__ import annotations

import contextlib
import os
import plistlib
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

from PIL import Image

from .base_client import (
    MoinkBusyError,
    MoinkTransportError,
    is_valid_device_id,
)
from .ble_transport import MoinkClient, create_moink_client, validate_transport_args
from .protocol import encode_image_to_frame, frame_payload_sha256, frame_tag64_hex

SERVICE_LABEL = "com.moink.desk"
LEGACY_SERVICE_LABEL = "com.moink.usbpush"
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "moink"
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
    """True iff device is idle (disp=0) and explicitly confirms live display (wp_act=0, disp_err=0, live=1)."""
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


def service_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{SERVICE_LABEL}.plist"


def service_log_paths(log_dir: Optional[Path] = None) -> tuple[Path, Path]:
    ld = log_dir or DEFAULT_CACHE_DIR
    return ld / "service.log", ld / "service.err.log"


def resolve_service_log_paths(
    *,
    plist_file: Optional[Path] = None,
    log_dir: Optional[Path] = None,
) -> tuple[Path, Path]:
    """Resolve stdout/stderr log paths, honoring StandardOutPath/StandardErrorPath in plist when present."""
    default_out, default_err = service_log_paths(log_dir)
    if log_dir is not None:
        return default_out, default_err
    pf = plist_file or service_plist_path()
    if pf.exists():
        try:
            with pf.open("rb") as f:
                data = plistlib.load(f)
            if isinstance(data, dict):
                out_raw = str(data.get("StandardOutPath") or "").strip()
                err_raw = str(data.get("StandardErrorPath") or "").strip()
                return (
                    Path(out_raw).expanduser() if out_raw else default_out,
                    Path(err_raw).expanduser() if err_raw else default_err,
                )
        except Exception:
            pass
    return default_out, default_err


def _is_legacy_service_args(prog_args: List[str]) -> bool:
    """Detect legacy LaunchAgent plists whose CLI args are incompatible with current `moink push`."""
    if not prog_args:
        return False
    if "--skip-unchanged" in prog_args or "moink_push" in prog_args:
        return True
    if "push" in prog_args and "--config" not in prog_args and "-c" not in prog_args:
        return True
    return False


def _is_launchctl_not_loaded(res: subprocess.CompletedProcess) -> bool:
    """Strictly match service-not-found (rc 3/113) while EXCLUDING domain errors (rc 112)."""
    stderr = (res.stderr or "").lower()
    if res.returncode == 112 or "could not find domain" in stderr:
        return False
    return res.returncode in (3, 113) or any(
        tok in stderr for tok in ("could not find service", "service not loaded", "no such process")
    )


def _tail_lines(path: Path, max_lines: int = 20) -> List[str]:
    try:
        if not path.exists():
            return []
        lines = [ln.rstrip() for ln in path.read_text(encoding="utf-8", errors="replace").splitlines()]
        return [ln for ln in lines if ln][-max_lines:]
    except Exception:
        return []


def start_service(
    *,
    config_path: str,
    interval_s: int = 300,
    via: str = "auto",
    port: Optional[str] = None,
    ble_addr: Optional[str] = None,
    ble_name: Optional[str] = None,
    keepalive: bool = True,
    project_dir: Optional[Path] = None,
    log_dir: Optional[Path] = None,
) -> Path:
    """Install and start the macOS launchd periodic push service (`moink service start`)."""
    via = validate_transport_args(via=via, port=port, ble_addr=ble_addr, ble_name=ble_name)
    if int(interval_s) < 30:
        raise ValueError(f"唤醒周期不能小于 30 秒，收到: {interval_s}")
    repo_root = (project_dir or Path(__file__).resolve().parent.parent).resolve()
    py = sys.executable

    prog_args = [
        py,
        "-m",
        "moink_cli",
        "push",
        "--config",
        str(Path(config_path).expanduser().resolve()),
        "--via",
        via,
        "--quiet-offline",
    ]
    if not keepalive:
        prog_args.append("--no-keepalive")
    if port:
        prog_args.extend(["--port", port])
    if ble_addr:
        prog_args.extend(["--ble-addr", ble_addr])
    if ble_name:
        prog_args.extend(["--ble-name", ble_name])

    out_log, err_log = service_log_paths(log_dir)
    out_log.parent.mkdir(parents=True, exist_ok=True)
    local_bin = str(Path.home() / ".local" / "bin")
    path_env = f"{local_bin}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

    plist_data = {
        "Label": SERVICE_LABEL,
        "ProgramArguments": prog_args,
        "WorkingDirectory": str(repo_root),
        "EnvironmentVariables": {
            "PYTHONPATH": str(repo_root),
            "PATH": path_env,
        },
        "StartInterval": int(interval_s),
        "RunAtLoad": True,
        "StandardOutPath": str(out_log),
        "StandardErrorPath": str(err_log),
    }

    plist_file = service_plist_path()
    legacy_plist = plist_file.with_name(f"{LEGACY_SERVICE_LABEL}.plist")
    uid = os.getuid()

    try:
        if legacy_plist.exists():
            bo_leg = subprocess.run(
                ["launchctl", "bootout", f"gui/{uid}/{LEGACY_SERVICE_LABEL}"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if bo_leg.returncode != 0 and not _is_launchctl_not_loaded(bo_leg):
                detail = (bo_leg.stderr or bo_leg.stdout or f"exit {bo_leg.returncode}").strip()
                raise MoinkTransportError(f"停止旧版后台服务 ({LEGACY_SERVICE_LABEL}) 失败: {detail}")
            legacy_plist.unlink()

        bo = subprocess.run(
            ["launchctl", "bootout", f"gui/{uid}/{SERVICE_LABEL}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if bo.returncode != 0 and not _is_launchctl_not_loaded(bo):
            detail = (bo.stderr or bo.stdout or f"exit {bo.returncode}").strip()
            raise MoinkTransportError(f"停止旧后台服务失败（保留原 plist 未修改）: {detail}")

        _atomic_write_bytes(plist_file, plistlib.dumps(plist_data))

        res = subprocess.run(
            ["launchctl", "bootstrap", f"gui/{uid}", str(plist_file)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
            raise MoinkTransportError(f"启动 launchd 后台服务失败: {detail}")
    except MoinkTransportError:
        raise
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise MoinkTransportError(f"执行 launchctl 失败: {exc}") from exc
    return plist_file


def stop_service() -> bool:
    """Stop and remove the macOS launchd periodic push service (`moink service stop`)."""
    plist_file = service_plist_path()
    legacy_plist = plist_file.with_name(f"{LEGACY_SERVICE_LABEL}.plist")
    uid = os.getuid()
    removed = False

    if legacy_plist.exists():
        try:
            res_leg = subprocess.run(
                ["launchctl", "bootout", f"gui/{uid}/{LEGACY_SERVICE_LABEL}"],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise MoinkTransportError(f"停止旧版后台服务失败（未删除旧 plist）: {exc}") from exc
        if res_leg.returncode != 0 and not _is_launchctl_not_loaded(res_leg):
            detail = (res_leg.stderr or res_leg.stdout or f"exit {res_leg.returncode}").strip()
            raise MoinkTransportError(f"停止旧版后台服务失败（保留旧 plist 未删除）: {detail}")
        legacy_plist.unlink()
        removed = True

    try:
        res = subprocess.run(
            ["launchctl", "bootout", f"gui/{uid}/{SERVICE_LABEL}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise MoinkTransportError(f"停止 launchd 后台服务失败（未删除 plist）: {exc}") from exc

    if res.returncode != 0 and not _is_launchctl_not_loaded(res):
        detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        raise MoinkTransportError(f"停止 launchd 后台服务失败（保留 plist 未删除）: {detail}")

    if plist_file.exists():
        plist_file.unlink()
        return True
    return removed or res.returncode == 0


def get_service_status(
    *,
    plist_file: Optional[Path] = None,
    log_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Inspect launchd plist, live loaded state, and recent log lines."""
    pf = plist_file or service_plist_path()
    out_log, err_log = service_log_paths(log_dir)
    if not pf.exists():
        legacy_pf = pf.with_name(f"{LEGACY_SERVICE_LABEL}.plist")
        return {
            "installed": False,
            "loaded": False,
            "plist": str(pf),
            "legacy_plist": str(legacy_pf) if legacy_pf.exists() else None,
            "log_out": str(out_log),
            "log_err": str(err_log),
        }

    try:
        with pf.open("rb") as f:
            data = plistlib.load(f)
    except Exception as exc:
        return {
            "installed": True,
            "corrupt": True,
            "error": str(exc),
            "plist": str(pf),
        }

    interval = data.get("StartInterval")
    prog_args = [str(a) for a in data.get("ProgramArguments", [])]
    if log_dir is None:
        out_raw = str(data.get("StandardOutPath") or "").strip()
        err_raw = str(data.get("StandardErrorPath") or "").strip()
        if out_raw:
            out_log = Path(out_raw).expanduser()
        if err_raw:
            err_log = Path(err_raw).expanduser()
    legacy_args = _is_legacy_service_args(prog_args)
    loaded: Optional[bool] = None
    load_error: Optional[str] = None
    if sys.platform == "darwin":
        try:
            uid = os.getuid()
            res = subprocess.run(
                ["launchctl", "print", f"gui/{uid}/{SERVICE_LABEL}"],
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
                load_error = (res.stderr or f"launchctl print exit {res.returncode}").strip()
        except subprocess.TimeoutExpired:
            loaded = None
            load_error = "launchctl print 超时"
        except Exception as exc:
            loaded = None
            load_error = str(exc)

    return {
        "installed": True,
        "corrupt": False,
        "loaded": loaded,
        "load_error": load_error,
        "legacy_args": legacy_args,
        "interval_s": interval,
        "plist": str(pf),
        "args": prog_args,
        "log_out": str(out_log),
        "log_err": str(err_log),
        "recent_log": _tail_lines(out_log, max_lines=3),
        "recent_err": _tail_lines(err_log, max_lines=3),
    }


def read_service_logs(
    *,
    err: bool = False,
    lines: int = 40,
    log_dir: Optional[Path] = None,
    plist_file: Optional[Path] = None,
) -> tuple[Path, List[str]]:
    out_log, err_log = resolve_service_log_paths(plist_file=plist_file, log_dir=log_dir)
    target = err_log if err else out_log
    return target, _tail_lines(target, max_lines=max(1, lines))
