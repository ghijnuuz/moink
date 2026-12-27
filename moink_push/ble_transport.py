"""BLE 5.0 (CoreBluetooth / bleak) transport and unified auto-select client factory.

Protocol (matching src/ble_frame.c):
  - Service: 6d6f696e-6b00-4000-8000-000000000001
  - INFO   (...0002, Read):   MOINK_USB PONG ... status line
  - CTRL   (...0003, Write):  8-byte MOUS command (+ 16B MoInk header for 'F')
  - DATA   (...0004, Write / Write Without Response):
                              2-byte big-endian seq + payload chunk (<= MTU-5 bytes).
                              Every `window_size` packets (and final packet) uses
                              Write-With-Response as a sync barrier aligned with
                              ESP32-C3 4 KB scratch flash writes.
  - STATUS (...0005, Notify): MOINK_USB ... reply lines (READY / OK / ERR / PONG)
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

from .protocol import (
    ARG_KEEP,
    BLE_CHR_CTRL_UUID,
    BLE_CHR_DATA_UUID,
    BLE_CHR_INFO_UUID,
    BLE_CHR_STATUS_UUID,
    BLE_NAME_PREFIX,
    BLE_SVC_UUID,
    BLESEC_CLEAR_PIN,
    BLESEC_SET_PIN,
    BLESEC_UNPAIR,
    CMD_ABORT,
    CMD_BLESEC,
    CMD_CLEAR,
    CMD_CONFIG,
    CMD_FRAME,
    CMD_PING,
    CMD_REBOOT,
    FRAME_HDR_LEN,
    FRAME_TOTAL_LEN,
    USB_MAGIC,
    build_usb_cmd,
    crc16_ccitt_false,
    parse_frame_header,
    parse_reply_line,
)
from .transport import (
    MoinkBusyError,
    MoinkDeviceNotFoundError,
    MoinkTransportError,
    MoinkUSBClient,
    find_moink_port,
)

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
    for addr, (dev, adv) in found.items():
        name = (dev.name or adv.local_name or "").strip()
        if name_filter and name_filter.lower() not in name.lower():
            continue
        rssi = int(adv.rssi) if adv.rssi is not None else -100
        results.append(BLEDeviceInfo(name=name or "(unnamed)", address=dev.address, rssi=rssi))

    # Fallback: if OS filter didn't return adv UUIDs (some platforms), match by MoInk- name prefix
    if not results:
        all_found = await BleakScanner.discover(timeout=max(2.0, timeout * 0.7), return_adv=True)
        for addr, (dev, adv) in all_found.items():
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
        self._label: str = address or name or "MoInk-BLE"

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

        # Try cached address quickly when no explicit filter is given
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


class MoinkBLEClient:
    """Synchronous high-level client matching MoinkUSBClient API over BLE 5.0 GATT."""

    def __init__(
        self,
        address: Optional[str] = None,
        name: Optional[str] = None,
        scan_timeout: float = 4.5,
        window_size: int = 16,
        backend: Optional[AsyncBLEBackend] = None,
    ) -> None:
        self._backend: AsyncBLEBackend = backend or _BleakBackend(
            address=address, name=name, scan_timeout=scan_timeout
        )
        self.window_size = max(1, int(window_size))
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._queue: Optional[asyncio.Queue[Dict[str, str]]] = None
        self._connected = False
        self.transport_name = "ble"

    @property
    def port(self) -> str:
        return self._backend.target_label

    def _run(self, coro):
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
        return self._loop.run_until_complete(coro)

    def _on_notify(self, _sender: Any, data: bytearray) -> None:
        text = bytes(data).decode("utf-8", errors="replace")
        for line in text.splitlines():
            parsed = parse_reply_line(line)
            if parsed is not None and self._queue is not None:
                self._queue.put_nowait(parsed)

    def _drain_queue(self) -> None:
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

        async def _do_open():
            self._queue = asyncio.Queue()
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
        if self._loop is not None:
            try:
                self._loop.close()
            except Exception:
                pass
            self._loop = None
            self._queue = None

    def __enter__(self) -> "MoinkBLEClient":
        return self.open()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _ensure_open(self) -> None:
        if not self._connected:
            self.open()

    def ping(self, timeout: float = 30.0) -> Dict[str, str]:
        """Read status via INFO characteristic (30s timeout allows macOS first-time PIN pairing)."""
        self._ensure_open()

        async def _do_ping():
            raw = await asyncio.wait_for(
                self._backend.read_gatt_char(BLE_CHR_INFO_UUID), timeout=timeout
            )
            text = raw.decode("utf-8", errors="replace").strip()
            parsed = parse_reply_line(text)
            if parsed is None or parsed.get("status") != "PONG":
                raise MoinkTransportError(f"Unexpected BLE INFO reply: {text!r}")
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
    ) -> Dict[str, str]:
        """Stream a 106,000-byte MoInk frame over BLE with seq numbers and window sync."""
        if len(frame) != FRAME_TOTAL_LEN:
            raise ValueError(f"Frame must be {FRAME_TOTAL_LEN} bytes, got {len(frame)}")
        parse_frame_header(frame[:FRAME_HDR_LEN])
        self._ensure_open()

        hdr = frame[:FRAME_HDR_LEN]
        payload = frame[FRAME_HDR_LEN:]

        async def _do_push() -> Dict[str, str]:
            assert self._queue is not None
            attempt = 0
            while True:
                self._drain_queue()
                await self._backend.write_gatt_char(
                    BLE_CHR_CTRL_UUID, build_usb_cmd(CMD_FRAME) + hdr, response=True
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
                raise MoinkTransportError(f"BLE 设备拒绝帧头: {rep.get('raw')}")

            # Effective chunk size: min(device ready mtu, local ATT MTU - 5, 240)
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

                # Fail fast if firmware already reported seq/flash error via notify
                if need_rsp and not is_last and not self._queue.empty():
                    early = self._queue.get_nowait()
                    if early.get("status") == "ERR":
                        raise MoinkTransportError(f"BLE 传帧中断: {early.get('raw')}")

            rep_ok = await self._wait_reply(timeout=12.0)
            if rep_ok.get("status") != "OK":
                raise MoinkTransportError(f"BLE 传帧失败: {rep_ok.get('raw')}")
            return rep_ok

        try:
            rep_ok = self._run(_do_push())
        except Exception as exc:
            # Best-effort abort so device releases RAM framebuffer lock immediately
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

        if wait_done:
            self.wait_display_idle(timeout=display_timeout)
        return rep_ok

    def wait_display_idle(self, timeout: float = 65.0, poll_interval: float = 1.5) -> Dict[str, str]:
        deadline = time.monotonic() + timeout
        time.sleep(0.3)
        last: Dict[str, str] = {}
        while time.monotonic() < deadline:
            last = self.ping(timeout=3.0)
            if last.get("disp") == "0":
                err = last.get("disp_err", "0")
                if err not in ("", "0"):
                    raise MoinkTransportError(f"设备刷屏失败 (disp_err={err}): {last.get('raw')}")
                return last
            time.sleep(poll_interval)
        raise MoinkTransportError(f"等待刷屏完成超时 ({timeout:.0f}s): {last}")

    def _ctrl_and_wait(self, cmd_bytes: bytes, timeout: float = 4.0) -> Dict[str, str]:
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

    def configure(
        self,
        panel: Optional[int] = None,
        vrot: Optional[int] = None,
        preset: Optional[int] = None,
        mark_setup_done: bool = False,
    ) -> Dict[str, str]:
        a0 = ARG_KEEP if panel is None else (panel & 0x7F)
        if mark_setup_done:
            a0 = (a0 & 0x7F) | 0x80 if panel is not None else 0xFE
        a1 = ARG_KEEP if vrot is None else (1 if vrot else 0)
        a2 = ARG_KEEP if preset is None else (preset & 0xFF)
        rep = self._ctrl_and_wait(build_usb_cmd(CMD_CONFIG, a0, a1, a2))
        if rep.get("status") != "OK":
            raise MoinkTransportError(f"BLE 配置失败: {rep.get('raw')}")
        return rep

    def clear_ghosting(self, cycles: int = 2) -> Dict[str, str]:
        c = max(1, min(4, int(cycles)))
        rep = self._ctrl_and_wait(build_usb_cmd(CMD_CLEAR, c))
        if rep.get("status") != "OK":
            raise MoinkTransportError(f"BLE 清残影失败: {rep.get('raw')}")
        return rep

    def set_ble_pin(self, pin: Optional[int]) -> Dict[str, str]:
        """Switch BLE security between Mode B (6-digit PIN) and Mode A (Just Works)."""
        if pin is None:
            cmd = build_usb_cmd(CMD_BLESEC, BLESEC_CLEAR_PIN)
        else:
            if not (0 <= int(pin) <= 999999):
                raise ValueError("BLE PIN 必须是 6 位数字 (000000..999999)")
            cmd = build_usb_cmd(CMD_BLESEC, BLESEC_SET_PIN) + struct.pack(">I", int(pin))
        rep = self._ctrl_and_wait(cmd)
        if rep.get("status") != "OK":
            raise MoinkTransportError(f"BLE 安全设置失败: {rep.get('raw')}")
        return rep

    def ble_unpair(self) -> Dict[str, str]:
        """Clear stored BLE bond (unlock for pairing a new Mac)."""
        rep = self._ctrl_and_wait(build_usb_cmd(CMD_BLESEC, BLESEC_UNPAIR))
        if rep.get("status") != "OK":
            raise MoinkTransportError(f"BLE 解绑失败: {rep.get('raw')}")
        return rep

    def reboot(self) -> Dict[str, str]:
        rep = self._ctrl_and_wait(build_usb_cmd(CMD_REBOOT))
        if rep.get("status") != "OK":
            raise MoinkTransportError(f"BLE 重启失败: {rep.get('raw')}")
        return rep


MoinkClient = Union[MoinkUSBClient, MoinkBLEClient]


def create_moink_client(
    *,
    via: Optional[str] = None,
    port: Optional[str] = None,
    ble_addr: Optional[str] = None,
    ble_name: Optional[str] = None,
    scan_timeout: float = 4.5,
) -> MoinkClient:
    """Create a MoInk client with default `--via auto` (USB first, BLE fallback).

    Precedence:
      1. Explicit `--port` -> USB
      2. Explicit `--ble-addr` / `--ble-name` -> BLE
      3. `--via` (or env `MOINK_VIA`, default `"auto"`):
         - `"usb"`: USB only
         - `"ble"`: BLE only
         - `"auto"`: instant local USB check first; if no USB port, fall back to BLE
    """
    if port:
        return MoinkUSBClient(port=port)
    if ble_addr or ble_name:
        return MoinkBLEClient(address=ble_addr, name=ble_name, scan_timeout=scan_timeout)

    mode = (via or os.environ.get("MOINK_VIA") or "auto").strip().lower()
    if mode == "usb":
        return MoinkUSBClient(port=None)
    if mode == "ble":
        return MoinkBLEClient(scan_timeout=scan_timeout)
    if mode != "auto":
        raise ValueError(f"Unsupported transport mode: {mode!r} (expected auto|usb|ble)")

    # Auto mode: instant local USB probe (<5 ms if no Espressif VID); verify MOUS if found
    try:
        usb_port = find_moink_port(None, verify_protocol=True)
        return MoinkUSBClient(port=usb_port)
    except MoinkDeviceNotFoundError:
        return MoinkBLEClient(scan_timeout=scan_timeout)


class MockBLEBackend:
    """In-memory mock of src/ble_frame.c NimBLE GATT server for offline tests."""

    def __init__(
        self,
        *,
        panel: int = 1,
        preset: int = 2,
        vrot: int = 0,
        mtu: int = 247,
        busy_once: bool = False,
        drop_seq: Optional[int] = None,
        disp_err: int = 0,
        label: str = "ble:MoInk-MOCK",
    ) -> None:
        self.panel = panel
        self.preset = preset
        self.vrot = vrot
        self.setup_done = 1
        self.ble_pin: Optional[int] = None
        self.bonded = 1
        self._mtu = mtu
        self._label = label
        self.busy_remaining = 1 if busy_once else 0
        self.drop_seq = drop_seq
        self.disp = 0
        self.disp_err = disp_err
        self.received_frames: List[bytes] = []
        self.write_rsp_count = 0
        self.write_nr_count = 0
        self.clear_cycles: List[int] = []
        self.reboot_count = 0

        self._notify_cb: Optional[Callable[[Any, bytearray], None]] = None
        self._rx_active = False
        self._cur_hdr = b""
        self._buf = bytearray()
        self._expect_len = 0
        self._expect_crc = 0
        self._expect_seq = 0

    @property
    def mtu_size(self) -> int:
        return self._mtu

    @property
    def target_label(self) -> str:
        return self._label

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        self._rx_active = False

    async def start_notify(self, uuid: str, cb: Callable[[Any, bytearray], None]) -> None:
        assert uuid == BLE_CHR_STATUS_UUID
        self._notify_cb = cb

    def _emit(self, line: str) -> None:
        if self._notify_cb:
            self._notify_cb(BLE_CHR_STATUS_UUID, bytearray((line + "\n").encode("utf-8")))

    def _status_line(self) -> str:
        pname = "A1" if self.panel == 1 else "A0"
        sec = "pin" if self.ble_pin is not None else "just_works"
        return (
            f"MOINK_USB PONG ver=R1.4.4-desk api=2 panel={pname} preset={self.preset} "
            f"vrot={self.vrot} disp={self.disp} disp_err={self.disp_err} bat_mv=4120 "
            f"heap=145000 usb=0 ble=1 ble_sec={sec} bonded={self.bonded} mtu={self._mtu - 5}"
        )

    async def read_gatt_char(self, uuid: str) -> bytes:
        assert uuid == BLE_CHR_INFO_UUID
        return self._status_line().encode("utf-8")

    async def write_gatt_char(self, uuid: str, data: bytes, response: bool = True) -> None:
        if uuid == BLE_CHR_CTRL_UUID:
            self._handle_ctrl(bytes(data))
            return
        if uuid == BLE_CHR_DATA_UUID:
            if response:
                self.write_rsp_count += 1
            else:
                self.write_nr_count += 1
            self._handle_data(bytes(data))
            return
        raise AssertionError(f"Unexpected char UUID: {uuid}")

    def _handle_ctrl(self, buf: bytes) -> None:
        if len(buf) < 8 or buf[:4] != USB_MAGIC:
            self._emit("MOINK_USB ERR bad_cmd")
            return
        cmd, a0, a1, a2 = buf[4], buf[5], buf[6], buf[7]
        if cmd == CMD_PING:
            self._emit(self._status_line())
        elif cmd == CMD_ABORT:
            self._rx_active = False
            self._emit("MOINK_USB OK aborted")
        elif cmd == CMD_FRAME:
            if len(buf) < 8 + FRAME_HDR_LEN:
                self._emit("MOINK_USB ERR bad_header")
                return
            hdr = buf[8 : 8 + FRAME_HDR_LEN]
            try:
                info = parse_frame_header(hdr)
            except ValueError:
                self._emit("MOINK_USB ERR bad_header")
                return
            if self.busy_remaining > 0:
                self.busy_remaining -= 1
                self._emit("MOINK_USB ERR busy")
                return
            self._rx_active = True
            self._cur_hdr = hdr
            self._buf.clear()
            self._expect_len = info["length"]
            self._expect_crc = info["crc"]
            self._expect_seq = 0
            self._emit(f"MOINK_USB READY mtu={self._mtu - 5}")
        elif cmd == CMD_CONFIG:
            reboot_needed = 0
            if a0 == 0xFE:
                self.setup_done = 1
            elif a0 != ARG_KEEP:
                if a0 & 0x80:
                    self.setup_done = 1
                self.panel = a0 & 0x7F
            if a1 != ARG_KEEP:
                self.vrot = 1 if a1 else 0
            if a2 != ARG_KEEP:
                if a2 != self.preset:
                    reboot_needed = 1
                self.preset = a2
            self._emit(
                f"MOINK_USB OK panel={'A1' if self.panel == 1 else 'A0'} "
                f"vrot={self.vrot} preset={self.preset} reboot_needed={reboot_needed}"
            )
        elif cmd == CMD_BLESEC:
            if a0 == BLESEC_CLEAR_PIN:
                self.ble_pin = None
                self.bonded = 0
                self._emit("MOINK_USB OK ble_sec=just_works bonded=0")
            elif a0 == BLESEC_SET_PIN:
                if len(buf) < 12:
                    self._emit("MOINK_USB ERR bad_pin")
                    return
                pin = struct.unpack(">I", buf[8:12])[0]
                if pin > 999999:
                    self._emit("MOINK_USB ERR bad_pin")
                    return
                self.ble_pin = pin
                self.bonded = 0
                self._emit("MOINK_USB OK ble_sec=pin bonded=0")
            elif a0 == BLESEC_UNPAIR:
                self.bonded = 0
                sec = "pin" if self.ble_pin is not None else "just_works"
                self._emit(f"MOINK_USB OK ble_sec={sec} bonded=0")
            else:
                self._emit("MOINK_USB ERR bad_subcmd")
        elif cmd == CMD_CLEAR:
            self.clear_cycles.append(a0)
            self._emit(f"MOINK_USB OK clearing cycles={a0}")
        elif cmd == CMD_REBOOT:
            self.reboot_count += 1
            self._emit("MOINK_USB OK rebooting")
        else:
            self._emit("MOINK_USB ERR unknown_cmd")

    def _handle_data(self, pkt: bytes) -> None:
        if not self._rx_active:
            return
        seq = struct.unpack(">H", pkt[:2])[0]
        if self.drop_seq is not None and seq == self.drop_seq:
            self.drop_seq = None
            return  # simulate dropped WNR packet so next seq triggers ERR seq
        if seq != self._expect_seq:
            self._rx_active = False
            self._emit(f"MOINK_USB ERR seq got={seq} want={self._expect_seq}")
            return
        self._buf.extend(pkt[2:])
        self._expect_seq += 1
        if len(self._buf) == self._expect_len:
            self._rx_active = False
            got_crc = crc16_ccitt_false(bytes(self._buf))
            if got_crc != self._expect_crc:
                self._emit(f"MOINK_USB ERR crc got={got_crc:04X} want={self._expect_crc:04X}")
            else:
                self.received_frames.append(self._cur_hdr + bytes(self._buf))
                self._emit(f"MOINK_USB OK bytes={len(self._buf)} crc={got_crc:04X}")
