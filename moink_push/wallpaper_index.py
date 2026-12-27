"""Local per-device wallpaper slot index (~/.cache/moink-push/wallpapers.json).

Matches src/store.c logical slot semantics (including physical-hole backfill insertion):
  - `record_wallpaper_add` INSERTS at the firmware-returned logical slot rather than overwriting;
  - `record_wallpaper_delete` deletes at logical slot and shifts subsequent entries;
  - Writes atomically (`mkstemp` + `os.replace`) and returns explicit success booleans;
  - On count mismatch against device `wp_cnt`, persists `synced=False` so stale filenames
    are hidden until rebuilt or cleared.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

DEFAULT_WP_INDEX_FILE = Path.home() / ".cache" / "moink-push" / "wallpapers.json"
UNKNOWN_SLOT_NAME = "(设备端已有 / 来源未知)"


def wallpaper_device_key(
    *, device_id: Optional[str] = None, endpoint: Optional[str] = None
) -> str:
    """Resolve a stable cache key preferring cross-channel chip ID (`dev:XXXX`)."""
    if device_id:
        return f"dev:{device_id}"
    if endpoint:
        ep = str(endpoint)
        if ep.startswith(("usb:", "ble:", "dev:")):
            return ep
        return f"usb:{ep}"
    return "default"


def _normalize_device_rec(raw_val: object) -> Dict[str, object]:
    if isinstance(raw_val, dict):
        raw_entries = raw_val.get("entries")
        entries = [e for e in raw_entries if isinstance(e, dict)] if isinstance(raw_entries, list) else []
        synced = bool(raw_val.get("synced", True))
        wp_cnt = raw_val.get("wp_cnt")
        return {
            "synced": synced,
            "wp_cnt": int(wp_cnt) if isinstance(wp_cnt, int) else len(entries),
            "entries": entries,
        }
    return {"synced": False, "wp_cnt": 0, "entries": []}


def _load_index(index_file: Path = DEFAULT_WP_INDEX_FILE) -> Dict[str, Dict[str, object]]:
    try:
        if not index_file.exists() or index_file.is_dir():
            return {}
        raw = json.loads(index_file.read_text(encoding="utf-8"))
        devs = raw.get("devices") if isinstance(raw, dict) else None
        if isinstance(devs, dict):
            return {str(k): _normalize_device_rec(v) for k, v in devs.items()}
    except Exception:
        pass
    return {}


def _save_index(
    devices: Dict[str, Dict[str, object]],
    index_file: Path = DEFAULT_WP_INDEX_FILE,
) -> bool:
    """Atomically persist index JSON via temp file + os.replace. Returns False on I/O failure."""
    tmp_name: Optional[str] = None
    try:
        if index_file.is_dir():
            return False
        index_file.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps({"devices": devices}, indent=2, ensure_ascii=False).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{index_file.name}.", suffix=".tmp", dir=str(index_file.parent)
        )
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, index_file)
        tmp_name = None
        return True
    except Exception:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        return False


def get_wallpaper_index_record(
    device_key: str,
    *,
    index_file: Path = DEFAULT_WP_INDEX_FILE,
) -> Optional[Dict[str, object]]:
    """Return raw normalized index record for `device_key`, or None if absent."""
    devs = _load_index(index_file)
    rec = devs.get(device_key)
    return dict(rec) if rec is not None else None


def load_wallpaper_entries(
    device_key: str,
    *,
    index_file: Path = DEFAULT_WP_INDEX_FILE,
) -> List[Dict[str, str]]:
    """Return local metadata list for `device_key` when synced."""
    rec = _load_index(index_file).get(device_key)
    if not rec or not rec.get("synced", True):
        return []
    return list(rec.get("entries", []))  # type: ignore[arg-type]


def reconcile_wallpaper_entries(
    device_key: str,
    device_cnt: int,
    *,
    index_file: Path = DEFAULT_WP_INDEX_FILE,
) -> Tuple[List[Dict[str, str]], bool, bool]:
    """Reconcile local index against authoritative `wp_cnt`.

    Returns `(entries, is_synced, persist_ok)`.
    On count mismatch, persists invalidation (`synced=False, entries=[]`) so stale
    filenames never resurrect if count later matches again.
    """
    devs = _load_index(index_file)
    rec = devs.get(device_key)

    if device_cnt <= 0:
        persist_ok = True
        if rec is not None and (
            rec.get("entries") or not rec.get("synced", True) or rec.get("wp_cnt") != 0
        ):
            devs[device_key] = {"synced": True, "wp_cnt": 0, "entries": []}
            persist_ok = _save_index(devs, index_file)
        return [], True, persist_ok

    if rec is None:
        return [], False, True

    entries: List[Dict[str, str]] = list(rec.get("entries", []))  # type: ignore[arg-type]
    synced = bool(rec.get("synced", True))

    if len(entries) == device_cnt:
        if synced or any(not e.get("unknown") for e in entries):
            return entries, synced, True
        return [], False, True

    devs[device_key] = {"synced": False, "wp_cnt": device_cnt, "entries": []}
    persist_ok = _save_index(devs, index_file)
    return [], False, persist_ok


def _make_unknown_entry() -> Dict[str, object]:
    return {"name": UNKNOWN_SLOT_NAME, "source": "", "added_at": "", "unknown": True}


def record_wallpaper_add(
    device_key: str,
    slot: int,
    *,
    source_path: str,
    wp_cnt: Optional[int] = None,
    expected_prev_cnt: Optional[int] = None,
    orientation: str = "portrait",
    fit: str = "cover",
    dither: str = "atkinson",
    index_file: Path = DEFAULT_WP_INDEX_FILE,
) -> bool:
    """Insert a newly uploaded wallpaper at firmware-returned logical `slot`."""
    if slot < 0:
        return False
    devs = _load_index(index_file)
    rec = devs.get(device_key, {"synced": True, "wp_cnt": 0, "entries": []})
    entries: List[Dict[str, object]] = list(rec.get("entries", []))  # type: ignore[arg-type]
    synced = bool(rec.get("synced", True))

    target_prev = (
        expected_prev_cnt
        if expected_prev_cnt is not None
        else (wp_cnt - 1 if wp_cnt is not None else None)
    )
    if target_prev is not None and (not synced or len(entries) != target_prev):
        entries = [_make_unknown_entry() for _ in range(max(0, target_prev))]
        synced = (target_prev == 0)

    p = Path(source_path).expanduser()
    entry: Dict[str, object] = {
        "name": p.name,
        "source": str(p.resolve()) if p.exists() else str(p),
        "added_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "orientation": orientation,
        "fit": fit,
        "dither": dither,
    }

    if slot > len(entries):
        while len(entries) < slot:
            entries.append(_make_unknown_entry())
        synced = False
    entries.insert(slot, entry)

    if wp_cnt is not None and len(entries) != wp_cnt:
        devs[device_key] = {"synced": False, "wp_cnt": wp_cnt, "entries": []}
    else:
        has_unknown = any(bool(e.get("unknown")) for e in entries)
        devs[device_key] = {
            "synced": synced and not has_unknown,
            "wp_cnt": wp_cnt if wp_cnt is not None else len(entries),
            "entries": entries,
        }
    return _save_index(devs, index_file)


def record_wallpaper_delete(
    device_key: str,
    slot: int,
    *,
    wp_cnt: Optional[int] = None,
    index_file: Path = DEFAULT_WP_INDEX_FILE,
) -> bool:
    """Remove logical slot `slot` and shift subsequent entries, verifying against `wp_cnt`."""
    devs = _load_index(index_file)
    rec = devs.get(device_key)
    if not rec:
        return True
    entries: List[Dict[str, object]] = list(rec.get("entries", []))  # type: ignore[arg-type]
    if 0 <= slot < len(entries) and (wp_cnt is None or len(entries) - 1 == wp_cnt):
        del entries[slot]
        has_unknown = any(bool(e.get("unknown")) for e in entries)
        devs[device_key] = {
            "synced": bool(rec.get("synced", True)) and not has_unknown,
            "wp_cnt": wp_cnt if wp_cnt is not None else len(entries),
            "entries": entries,
        }
    else:
        devs[device_key] = {
            "synced": False,
            "wp_cnt": wp_cnt if wp_cnt is not None else 0,
            "entries": [],
        }
    return _save_index(devs, index_file)


def record_wallpaper_clear(
    device_key: str,
    *,
    index_file: Path = DEFAULT_WP_INDEX_FILE,
) -> bool:
    """Clear local wallpaper metadata for `device_key`."""
    devs = _load_index(index_file)
    devs[device_key] = {"synced": True, "wp_cnt": 0, "entries": []}
    return _save_index(devs, index_file)
