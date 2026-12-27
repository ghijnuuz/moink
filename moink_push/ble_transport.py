"""BLE 5.0 (CoreBluetooth / bleak) transport and unified auto-select client factory.

Protocol (matching src/ble_frame.c + src/desk_cmd.c):
  - Service: 6d6f696e-6b00-4000-8000-000000000001
  - INFO   (...0002, Read):   MOINK_USB PONG ... full status line (GATT long read)
  - CTRL   (...0003, Write):  8-byte MOUS command (+ 16B MoInk header for 'F')
  - DATA   (...0004, Write / Write Without Response):
                              2-byte big-endian seq + payload chunk (<= MTU-5 bytes).
                              Every `window_size` packets (and final packet) uses
                              Write-With-Response as a sync barrier.
  - STATUS (...0005, Notify): MOINK_USB ... reply lines split into <= (MTU-3) byte chunks
                              and terminated by '\\n'; client reassembles lines across chunks
                              so even MTU=23 (20 B payload) never truncates replies.
"""

from __future__ import annotations

import asyncio
import json
import os
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Union

from .base_client import (
    BaseMoinkClient,
    MoinkBusyError,
    MoinkDeviceNotFoundError,
    MoinkTransportError,
    _is_valid_tag64,
    _require_fields,
)
from .protocol import (
    BLE_CHR_CTRL_UUID,
    BLE_CHR_DATA_UUID,
    BLE_CHR_INFO_UUID,
    BLE_CHR_STATUS_UUID,
    BLE_NAME_PREFIX,
    BLE_SVC_UUID,
    CMD_ABORT,
    CMD_FRAME,
    FRAME_HDR_LEN,
    FRAME_TARGET_LIVE,
    FRAME_TARGET_WALLPAPER,
    FRAME_TOTAL_LEN,
    WP_MAX_SLOTS,
    build_usb_cmd,
    parse_frame_header,
    parse_reply_line,
)
from .transport import MoinkUSBClient, find_moink_port

BLE_CACHE_FILE = Path.home() / ".cache" / "moink-push" / "last_ble.json"


@dataclass
class BLEDeviceInfo:
    name: str
    address: str
    rssi: int


class AsyncBLEBackend(Protocol):
    """Minimal async BLE GATT backend interface (implemented by bleak or MockBLEBackend)."""

    @property
    def mtu_size(self) -> int: ...

    @property
    def target_label(self) -> str: ...

    async def connect(self) -> None: ...
    async def disconnect(self) -> None: ...
    async def start_notify(self, uuid: str, cb: Callable[[Any, bytearray], None]) -> None: ...
    async def read_gatt_char(self, uuid: str) -> bytes: ...
    async def write_gatt_char(self, uuid: str, data: bytes, response: bool = True) -> None: ...


def _save_last_ble(address: str, name: str) -> None:
    try:
        BLE_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        BLE_CACHE_FILE.write_text(
            json.dumps({"address": address, "name": name, "ts": int(time.time())}, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


def _load_last_ble() -> Optional[Dict[str, str]]:
    try:
        if BLE_CACHE_FILE.exists():
            return json.loads(BLE_CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None
    return None


async def _async_scan_ble(
    timeout: float = 4.0, name_filter: Optional[str] = None
) -> List[BLEDeviceInfo]:
    try:
        from bleak import BleakScanner
    except ImportError as exc:
        raise MoinkTransportError("未安装 bleak（BLE 依赖），请先安装 bleak") from exc

    found = await BleakScanner.discover(
        timeout=timeout,
        service_uuids=[BLE_SVC_UUID],
        return_adv=True,
    )
    results: List[BLEDeviceInfo] = []
    for _addr, (dev, adv) in found.items():
        name = (dev.name or adv.local_name or "").strip()
        if name_filter and name_filter.lower() not in name.lower():
            continue
        rssi = int(adv.rssi) if adv.rssi is not None else -100
        results.append(BLEDeviceInfo(name=name or "(unnamed)", address=dev.address, rssi=rssi))

    if not results:
        all_found = await BleakScanner.discover(timeout=max(2.0, timeout * 0.7), return_adv=True)
        for _addr, (dev, adv) in all_found.items():
            name = (dev.name or adv.local_name or "").strip()
            svcs = [u.lower() for u in (adv.service_uuids or [])]
            matched = BLE_SVC_UUID in svcs or name.startswith(BLE_NAME_PREFIX)
            if not matched:
                continue
            if name_filter and name_filter.lower() not in name.lower():
                continue
            rssi = int(adv.rssi) if adv.rssi is not None else -100
            results.append(BLEDeviceInfo(name=name or "(unnamed)", address=dev.address, rssi=rssi))

    results.sort(key=lambda d: d.rssi, reverse=True)
    return results


def scan_ble_devices(timeout: float = 4.0, name_filter: Optional[str] = None) -> List[BLEDeviceInfo]:
    """Synchronously scan for nearby MoInk Desk BLE peripherals."""
    try:
        return asyncio.run(_async_scan_ble(timeout=timeout, name_filter=name_filter))
    except MoinkTransportError:
        raise
    except Exception as exc:
        raise MoinkTransportError(f"BLE 扫描失败: {exc}") from exc


class _BleakBackend:
    """Real bleak (macOS CoreBluetooth) GATT backend."""

    def __init__(
        self,
        address: Optional[str] = None,
        name: Optional[str] = None,
        scan_timeout: float = 4.5,
    ) -> None:
        self._address_arg = address
        self._name_arg = name
        self._scan_timeout = scan_timeout
        self._client: Any = None
        self._label: str = (
            f"ble:{name}" if name else (f"ble:{address}" if address else "ble:MoInk-BLE")
        )

    @property
    def mtu_size(self) -> int:
        if self._client is None:
            return 23
        try:
            return int(self._client.mtu_size)
        except Exception:
            return 185

    @property
    def target_label(self) -> str:
        return self._label

    async def connect(self) -> None:
        try:
            from bleak import BleakClient
        except ImportError as exc:
            raise MoinkTransportError("未安装 bleak（BLE 依赖），请先安装 bleak") from exc

        target_addr = self._address_arg
        target_name = self._name_arg or ""

        if not target_addr and not self._name_arg:
            cached = _load_last_ble()
            if cached and cached.get("address"):
                try:
                    c = BleakClient(cached["address"], timeout=4.0)
                    await c.connect()
                    self._client = c
                    self._label = f"ble:{cached.get('name') or cached['address']}"
                    return
                except Exception:
                    pass

        if not target_addr:
            devices = await _async_scan_ble(timeout=self._scan_timeout, name_filter=self._name_arg)
            if not devices:
                raise MoinkDeviceNotFoundError(
                    "未扫描到 MoInk Desk 蓝牙设备（BLE Service UUID 6d6f696e-...0001）。"
                    "请确认设备已刷入 moink_desk 固件并已开机。"
                )
            best = devices[0]
            target_addr = best.address
            target_name = best.name

        client = BleakClient(target_addr, timeout=10.0)
        await client.connect()
        self._client = client
        self._label = f"ble:{target_name or target_addr}"
        _save_last_ble(target_addr, target_name or target_addr)

    async def disconnect(self) -> None:
        if self._client is not None:
            try:
                await self._client.disconnect()
            except Exception:
                pass
            finally:
                self._client = None

    async def start_notify(self, uuid: str, cb: Callable[[Any, bytearray], None]) -> None:
        assert self._client is not None
        await self._client.start_notify(uuid, cb)

    async def read_gatt_char(self, uuid: str) -> bytes:
        assert self._client is not None
        return bytes(await self._client.read_gatt_char(uuid))

    async def write_gatt_char(self, uuid: str, data: bytes, response: bool = True) -> None:
        assert self._client is not None
        await self._client.write_gatt_char(uuid, data, response=response)


class MoinkBLEClient(BaseMoinkClient):
    """Synchronous high-level client matching MoinkUSBClient API over BLE 5.0 GATT."""

    transport_name = "ble"

    def __init__(
        self,
        address: Optional[str] = None,
        name: Optional[str] = None,
        scan_timeout: float = 4.5,
        window_size: int = 16,
        backend: Optional[AsyncBLEBackend] = None,
    ) -> None:
        if backend is None and address and name:
            raise ValueError("--ble-addr 与 --ble-name 不能同时指定，请只传其中一个")
        self._backend: AsyncBLEBackend = backend or _BleakBackend(
            address=address, name=name, scan_timeout=scan_timeout
        )
        self.window_size = max(1, int(window_size))
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._queue: Optional[asyncio.Queue[Dict[str, str]]] = None
        self._notify_buf = bytearray()
        self._connected = False
        self._device_id = None
        self._wp_supported = None

    @property
    def port(self) -> str:
        return self._backend.target_label

    def _run(self, coro):
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
        return self._loop.run_until_complete(coro)

    def _on_notify(self, _sender: Any, data: bytearray) -> None:
        """Reassemble complete '\\n'-terminated protocol lines across arbitrary MTU chunks."""
        self._notify_buf.extend(bytes(data))
        while True:
            nl = self._notify_buf.find(b"\n")
            if nl < 0:
                # Cap runaway buffer if peer ever emits non-delimited garbage
                if len(self._notify_buf) > 1024:
                    self._notify_buf.clear()
                return
            raw_line = bytes(self._notify_buf[: nl + 1])
            del self._notify_buf[: nl + 1]
            text = raw_line.decode("utf-8", errors="replace").strip()
            parsed = parse_reply_line(text)
            if parsed is not None and self._queue is not None:
                self._queue.put_nowait(parsed)

    def _drain_queue(self) -> None:
        self._notify_buf.clear()
        if self._queue is None:
            return
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def _wait_reply(self, timeout: float = 4.0) -> Dict[str, str]:
        assert self._queue is not None
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise MoinkTransportError(f"等待 BLE 设备响应超时 ({timeout:.1f}s)") from exc

    def open(self) -> "MoinkBLEClient":
        if self._connected:
            return self
        self._reset_session_state()

        async def _do_open():
            self._queue = asyncio.Queue()
            self._notify_buf.clear()
            await self._backend.connect()
            await self._backend.start_notify(BLE_CHR_STATUS_UUID, self._on_notify)

        try:
            self._run(_do_open())
            self._connected = True
            return self
        except MoinkTransportError:
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise MoinkTransportError(f"BLE 连接失败: {exc}") from exc

    def close(self) -> None:
        if self._connected:
            try:
                self._run(self._backend.disconnect())
            except Exception:
                pass
            self._connected = False
        self._notify_buf.clear()
        self._reset_session_state()
        if self._loop is not None:
            try:
                self._loop.close()
            except Exception:
                pass
            self._loop = None
            self._queue = None

    def _ensure_open(self) -> None:
        if not self._connected:
            self.open()

    def _send_ctrl(self, cmd_bytes: bytes, timeout: float = 4.0) -> Dict[str, str]:
        self._ensure_open()

        async def _do():
            self._drain_queue()
            await self._backend.write_gatt_char(BLE_CHR_CTRL_UUID, cmd_bytes, response=True)
            return await self._wait_reply(timeout=timeout)

        try:
            return self._run(_do())
        except MoinkTransportError:
            raise
        except Exception as exc:
            raise MoinkTransportError(f"BLE 控制指令异常: {exc}") from exc

    def ping(self, timeout: float = 30.0, *, keepalive: bool = False) -> Dict[str, str]:
        """Read full status via INFO char, or send CTRL PING (a0=1) for short keepalive Notify."""
        if keepalive:
            return super().ping(timeout=timeout, keepalive=True)

        self._ensure_open()

        async def _do_ping():
            raw = await asyncio.wait_for(
                self._backend.read_gatt_char(BLE_CHR_INFO_UUID), timeout=timeout
            )
            text = raw.decode("utf-8", errors="replace").strip()
            parsed = parse_reply_line(text)
            if parsed is None or parsed.get("status") != "PONG":
                raise MoinkTransportError(f"Unexpected BLE INFO reply: {text!r}")
            _require_fields(parsed, ("ver", "api", "panel", "disp"), "BLE INFO 状态")
            if "tag" in parsed and not _is_valid_tag64(parsed.get("tag")):
                raise MoinkTransportError(f"BLE INFO 状态 tag 字段非法: {text!r}")
            if "id" in parsed:
                self._record_device_id(parsed)
            self._record_capabilities(parsed)
            return parsed

        try:
            return self._run(_do_ping())
        except MoinkTransportError:
            raise
        except Exception as exc:
            raise MoinkTransportError(f"BLE 读取状态失败: {exc}") from exc

    def push_frame(
        self,
        frame: bytes,
        wait_done: bool = False,
        busy_retries: int = 6,
        busy_retry_delay: float = 5.0,
        display_timeout: float = 65.0,
        *,
        save_wallpaper: bool = False,
        show_wallpaper: bool = False,
    ) -> Dict[str, str]:
        """Stream a 106,000-byte MoInk frame over BLE with seq numbers and window sync."""
        if len(frame) != FRAME_TOTAL_LEN:
            raise ValueError(f"Frame must be {FRAME_TOTAL_LEN} bytes, got {len(frame)}")
        parse_frame_header(frame[:FRAME_HDR_LEN])
        self._ensure_open()
        if save_wallpaper:
            self._ensure_wallpaper_ready()

        hdr = frame[:FRAME_HDR_LEN]
        payload = frame[FRAME_HDR_LEN:]
        a0 = FRAME_TARGET_WALLPAPER if save_wallpaper else FRAME_TARGET_LIVE
        a1 = 1 if (save_wallpaper and show_wallpaper) else 0

        async def _do_push() -> Dict[str, str]:
            assert self._queue is not None
            attempt = 0
            while True:
                self._drain_queue()
                await self._backend.write_gatt_char(
                    BLE_CHR_CTRL_UUID, build_usb_cmd(CMD_FRAME, a0, a1) + hdr, response=True
                )
                rep = await self._wait_reply(timeout=6.0)
                st = rep.get("status")
                if st == "READY":
                    break
                if st == "ERR" and rep.get("detail", "").startswith("busy"):
                    attempt += 1
                    if attempt <= busy_retries:
                        await asyncio.sleep(busy_retry_delay)
                        continue
                    raise MoinkBusyError(f"设备正在刷屏，重试 {busy_retries} 次仍忙")
                if st == "ERR" and rep.get("detail", "").startswith("store_full"):
                    raise MoinkTransportError(
                        f"设备壁纸库已满（最多 {WP_MAX_SLOTS} 张），请先用 `moink wp rm <槽号>` 或 `moink wp clear` 清理后再上传"
                    )
                raise MoinkTransportError(f"BLE 设备拒绝帧头: {rep.get('raw')}")

            dev_chunk = int(rep.get("mtu", "180"))
            local_chunk = max(18, self._backend.mtu_size - 5)
            chunk_sz = max(18, min(dev_chunk, local_chunk, 240))

            total_pkts = (len(payload) + chunk_sz - 1) // chunk_sz
            mv = memoryview(payload)

            for seq in range(total_pkts):
                off = seq * chunk_sz
                chunk = mv[off : off + chunk_sz].tobytes()
                pkt = struct.pack(">H", seq) + chunk
                is_last = seq == total_pkts - 1
                need_rsp = is_last or ((seq + 1) % self.window_size == 0)

                await self._backend.write_gatt_char(BLE_CHR_DATA_UUID, pkt, response=need_rsp)

                if need_rsp and not is_last and not self._queue.empty():
                    early = self._queue.get_nowait()
                    if early.get("status") == "ERR":
                        raise MoinkTransportError(f"BLE 传帧中断: {early.get('raw')}")

            rep_ok = await self._wait_reply(timeout=15.0)
            if rep_ok.get("status") != "OK":
                if rep_ok.get("detail", "").startswith("store_full"):
                    raise MoinkTransportError(
                        f"设备壁纸库已满（最多 {WP_MAX_SLOTS} 张），请先删除旧壁纸后再上传"
                    )
                raise MoinkTransportError(f"BLE 传帧失败: {rep_ok.get('raw')}")
            if save_wallpaper:
                self._validate_wallpaper_save_reply(rep_ok, expected_show=show_wallpaper)
            return rep_ok

        try:
            rep_ok = self._run(_do_push())
        except Exception as exc:
            try:
                self._run(
                    self._backend.write_gatt_char(
                        BLE_CHR_CTRL_UUID, build_usb_cmd(CMD_ABORT), response=True
                    )
                )
            except Exception:
                pass
            if isinstance(exc, MoinkTransportError):
                raise
            raise MoinkTransportError(f"BLE 传图连接异常: {exc}") from exc

        if wait_done and (not save_wallpaper or rep_ok.get("show") == "1"):
            self.wait_display_idle(timeout=display_timeout)
        return rep_ok


MoinkClient = Union[MoinkUSBClient, MoinkBLEClient]


def validate_transport_args(
    *,
    via: Optional[str] = None,
    port: Optional[str] = None,
    ble_addr: Optional[str] = None,
    ble_name: Optional[str] = None,
) -> str:
    """Validate transport option combinations and return normalized mode ('auto'|'usb'|'ble')."""
    if ble_addr and ble_name:
        raise MoinkTransportError("--ble-addr 与 --ble-name 不能同时指定，请只传其中一个")
    if port and (ble_addr or ble_name):
        raise MoinkTransportError("--port 与 --ble-addr / --ble-name 不能同时指定")
    mode = (via or os.environ.get("MOINK_VIA") or "auto").strip().lower()
    if mode not in ("auto", "usb", "ble"):
        raise ValueError(f"Unsupported transport mode: {mode!r} (expected auto|usb|ble)")
    if via is not None:
        if mode == "usb" and (ble_addr or ble_name):
            raise MoinkTransportError("--via usb 不能与 --ble-addr / --ble-name 同时指定")
        if mode == "ble" and port:
            raise MoinkTransportError("--via ble 不能与 --port 同时指定")
    return mode


def create_moink_client(
    *,
    via: Optional[str] = None,
    port: Optional[str] = None,
    ble_addr: Optional[str] = None,
    ble_name: Optional[str] = None,
    scan_timeout: float = 4.5,
) -> MoinkClient:
    """Create a MoInk client with default `--via auto` (USB first, BLE fallback)."""
    mode = validate_transport_args(via=via, port=port, ble_addr=ble_addr, ble_name=ble_name)
    if port:
        return MoinkUSBClient(port=port)
    if ble_addr or ble_name:
        return MoinkBLEClient(address=ble_addr, name=ble_name, scan_timeout=scan_timeout)

    if mode == "usb":
        return MoinkUSBClient(port=None)
    if mode == "ble":
        return MoinkBLEClient(scan_timeout=scan_timeout)

    try:
        usb_port = find_moink_port(None, verify_protocol=True)
        return MoinkUSBClient(port=usb_port)
    except MoinkDeviceNotFoundError:
        return MoinkBLEClient(scan_timeout=scan_timeout)
