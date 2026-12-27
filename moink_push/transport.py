"""USB-Serial/JTAG transport for ESP32-C3 MoInk boards (macOS / Linux / Windows).

CRITICAL hardware detail for the Xianyu V1.0 integrated board:
  - The 3.3 V LDO (RT9080-33GJ5) EN pin is ONLY driven by SW1 + GPIO2 (LOCK),
    NOT by VBUS_5V.
  - On ESP32-C3 native USB-Serial/JTAG, asserting (RTS=True, DTR=False) resets
    the chip, which resets GPIO2 -> cuts LDO_EN -> powers off the board!
  - Stock pySerial 3.5 `Serial.open()` toggles DTR first and RTS second in two
    separate ioctls, briefly visiting (RTS=1, DTR=0) right after `os.open()`.
  - Therefore `_NoResetSerial` overrides `_reconfigure_port`, `_update_dtr_state`,
    and `_update_rts_state` on POSIX to clear HUPCL and update RTS+DTR together
    in a single atomic `TIOCMSET` ioctl, never entering (RTS=1, DTR=0).
"""

from __future__ import annotations

import os
import struct
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Protocol

from .protocol import (
    ARG_KEEP,
    BLESEC_CLEAR_PIN,
    BLESEC_SET_PIN,
    BLESEC_UNPAIR,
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

# Espressif native ESP32-C3 USB-Serial/JTAG
ESP32C3_VID = 0x303A
ESP32C3_PID = 0x1001

# Common USB-UART bridges (shown in `ports`, NOT auto-selected without `--port`)
FALLBACK_VIDS = {
    0x303A: 0,  # Espressif native USB
    0x1A86: 1,  # CH340/CH343
    0x10C4: 2,  # CP210x
    0x0403: 3,  # FTDI
}


class MoinkTransportError(RuntimeError):
    """Base error for USB / BLE communication with MoInk."""


class MoinkDeviceNotFoundError(MoinkTransportError):
    """No MoInk USB or BLE device was found."""


class MoinkBusyError(MoinkTransportError):
    """Device is currently refreshing the e-ink panel."""


@dataclass
class PortInfo:
    device: str
    vid: Optional[int]
    pid: Optional[int]
    description: str
    serial_number: Optional[str]


def list_usb_ports() -> List[PortInfo]:
    """List candidate serial ports, sorted with ESP32-C3 native USB first."""
    try:
        from serial.tools import list_ports
    except ImportError as exc:
        raise MoinkTransportError("pyserial is not installed; run inside .venv") from exc

    ports: List[PortInfo] = []
    for p in list_ports.comports():
        dev = p.device
        # On macOS always prefer /dev/cu.* over /dev/tty.* (tty.* blocks waiting for DCD)
        if dev.startswith("/dev/tty."):
            cu = "/dev/cu." + dev[len("/dev/tty.") :]
            if os.path.exists(cu):
                dev = cu
        ports.append(
            PortInfo(
                device=dev,
                vid=getattr(p, "vid", None),
                pid=getattr(p, "pid", None),
                description=p.description or "",
                serial_number=getattr(p, "serial_number", None),
            )
        )

    def sort_key(pi: PortInfo):
        is_c3 = 0 if (pi.vid == ESP32C3_VID and pi.pid == ESP32C3_PID) else 1
        vid_rank = FALLBACK_VIDS.get(pi.vid, 99) if pi.vid is not None else 100
        return (is_c3, vid_rank, pi.device)

    ports.sort(key=sort_key)
    return ports


def _probe_usb_moink(device: str, timeout: float = 0.6) -> bool:
    """Return True iff `device` answers a MOUS PING with a valid MOINK_USB PONG."""
    try:
        with MoinkUSBClient(port=device) as cli:
            rep = cli.ping(timeout=timeout)
            return rep.get("status") == "PONG"
    except Exception:
        return False


def find_moink_port(preferred: Optional[str] = None, *, verify_protocol: bool = False) -> str:
    """Resolve the MoInk ESP32-C3 USB serial port.

    - If `preferred` (`--port`) is provided, returns it verbatim.
    - Otherwise STRICTLY filters for Espressif native USB (VID 0x303A) so unrelated
      USB serial devices never receive MOUS bytes or block BLE fallback.
    - When `verify_protocol=True` or multiple Espressif ports exist, probes each
      candidate with MOUS PING and picks the first verified MoInk Desk port.
    """
    if preferred:
        return preferred

    c3 = [p for p in list_usb_ports() if p.vid == ESP32C3_VID]
    if not c3:
        raise MoinkDeviceNotFoundError(
            "未检测到 MoInk ESP32-C3 USB 设备（VID 0x303A）。"
            "提示：V1.0 整合板插上 USB 后需按一下机身按键开机；若使用非原生 USB 桥接请显式传 --port。"
        )

    if verify_protocol or len(c3) > 1:
        for cand in c3:
            if _probe_usb_moink(cand.device, timeout=0.6):
                return cand.device
        raise MoinkDeviceNotFoundError(
            f"检测到 {len(c3)} 个 Espressif USB 串口（{[p.device for p in c3]}），"
            "但未收到 MoInk Desk MOUS 握手响应。请确认已刷入 moink_desk 固件并已开机。"
        )

    return c3[0].device


def _apply_posix_modem_atomic(fd: int, *, rts: bool = False, dtr: bool = False) -> None:
    """Clear HUPCL and set RTS+DTR together in ONE atomic TIOCMSET ioctl.

    Because both bits are written in a single kernel ioctl, ESP32-C3 never sees the
    intermediate (RTS=1, DTR=0) state that triggers hardware reset / LDO drop.
    """
    if os.name == "nt":
        return
    try:
        import fcntl
        import termios

        attrs = termios.tcgetattr(fd)
        if attrs[2] & termios.HUPCL:
            attrs[2] &= ~termios.HUPCL
            termios.tcsetattr(fd, termios.TCSANOW, attrs)

        buf = struct.pack("I", 0)
        cur = struct.unpack("I", fcntl.ioctl(fd, termios.TIOCMGET, buf))[0]
        target = cur & ~(termios.TIOCM_RTS | termios.TIOCM_DTR)
        if rts:
            target |= termios.TIOCM_RTS
        if dtr:
            target |= termios.TIOCM_DTR
        fcntl.ioctl(fd, termios.TIOCMSET, struct.pack("I", target))
    except OSError:
        # Virtual/PTY ports (e.g., tests) may not implement TIOCMGET/SET
        pass


def _make_no_reset_serial_class():
    """Return a pySerial Serial subclass that never glitches (RTS=1, DTR=0) on open/close."""
    import serial

    class _NoResetSerial(serial.Serial):
        def _reconfigure_port(self, force_update: bool = False):  # type: ignore[override]
            super()._reconfigure_port(force_update=force_update)
            if os.name != "nt" and getattr(self, "fd", None) is not None:
                _apply_posix_modem_atomic(
                    self.fd,
                    rts=bool(getattr(self, "_rts_state", False)),
                    dtr=bool(getattr(self, "_dtr_state", False)),
                )

        def _update_dtr_state(self):  # type: ignore[override]
            if os.name != "nt" and getattr(self, "fd", None) is not None:
                _apply_posix_modem_atomic(
                    self.fd,
                    rts=bool(getattr(self, "_rts_state", False)),
                    dtr=bool(getattr(self, "_dtr_state", False)),
                )
            else:
                super()._update_dtr_state()

        def _update_rts_state(self):  # type: ignore[override]
            if os.name != "nt" and getattr(self, "fd", None) is not None:
                _apply_posix_modem_atomic(
                    self.fd,
                    rts=bool(getattr(self, "_rts_state", False)),
                    dtr=bool(getattr(self, "_dtr_state", False)),
                )
            else:
                super()._update_rts_state()

    return _NoResetSerial


class ByteStream(Protocol):
    """Minimal stream interface shared by real pyserial and MockMoinkStream."""

    def write(self, data: bytes) -> int: ...
    def flush(self) -> None: ...
    def read(self, size: int = 1) -> bytes: ...
    def reset_input_buffer(self) -> None: ...
    def close(self) -> None: ...


class MoinkUSBClient:
    """High-level client speaking the MOUS protocol over ESP32-C3 USB-Serial/JTAG."""

    def __init__(
        self,
        port: Optional[str] = None,
        baudrate: int = 115200,
        stream: Optional[ByteStream] = None,
        chunk_size: int = 1024,
        chunk_delay: float = 0.0,
    ) -> None:
        self._port_arg = port
        self.port: Optional[str] = port
        self.baudrate = baudrate
        self._external_stream = stream
        self._ser: Optional[ByteStream] = stream
        self.chunk_size = chunk_size
        self.chunk_delay = chunk_delay
        self._rx_buf = bytearray()
        self.transport_name = "usb"

    def open(self) -> "MoinkUSBClient":
        if self._ser is not None:
            return self
        try:
            serial_cls = _make_no_reset_serial_class()
        except ImportError as exc:
            raise MoinkTransportError("pyserial is not installed") from exc

        resolved = find_moink_port(self._port_arg)
        self.port = resolved

        ser = serial_cls()
        ser.port = resolved
        ser.baudrate = self.baudrate
        ser.timeout = 0.2
        ser.write_timeout = 5.0
        ser.rtscts = False
        ser.dsrdtr = False
        ser.xonxoff = False
        # Set both False BEFORE open(); _NoResetSerial clears RTS+DTR atomically inside open()
        ser.rts = False
        ser.dtr = False
        try:
            ser.open()
        except MoinkTransportError:
            raise
        except Exception as exc:
            raise MoinkTransportError(f"打开 USB 串口 {resolved} 失败: {exc}") from exc

        self._ser = ser
        self._rx_buf.clear()
        return self

    def close(self) -> None:
        if self._ser is not None and self._external_stream is None:
            try:
                if hasattr(self._ser, "fileno"):
                    _apply_posix_modem_atomic(self._ser.fileno(), rts=False, dtr=False)
            except Exception:
                pass
            try:
                self._ser.close()
            finally:
                self._ser = None

    def __enter__(self) -> "MoinkUSBClient":
        return self.open()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _require_stream(self) -> ByteStream:
        if self._ser is None:
            self.open()
        assert self._ser is not None
        return self._ser

    def _safe_write(self, data: bytes) -> None:
        ser = self._require_stream()
        try:
            ser.write(data)
        except MoinkTransportError:
            raise
        except Exception as exc:
            raise MoinkTransportError(f"USB 写入异常: {exc}") from exc

    def _safe_flush(self) -> None:
        ser = self._require_stream()
        try:
            ser.flush()
        except MoinkTransportError:
            raise
        except Exception as exc:
            raise MoinkTransportError(f"USB flush 异常: {exc}") from exc

    def _read_reply(self, timeout: float = 3.0) -> Dict[str, str]:
        """Read lines until a 'MOINK_USB ...' protocol reply arrives (ignoring ESP_LOG)."""
        ser = self._require_stream()
        deadline = time.monotonic() + timeout
        ignored: List[str] = []

        while time.monotonic() < deadline:
            nl = self._rx_buf.find(b"\n")
            if nl >= 0:
                raw_line = bytes(self._rx_buf[: nl + 1])
                del self._rx_buf[: nl + 1]
                text = raw_line.decode("utf-8", errors="replace").strip()
                parsed = parse_reply_line(text)
                if parsed is not None:
                    return parsed
                if text:
                    ignored.append(text)
                continue

            try:
                chunk = ser.read(256)
            except MoinkTransportError:
                raise
            except Exception as exc:
                raise MoinkTransportError(f"USB 读取异常: {exc}") from exc

            if chunk:
                self._rx_buf.extend(chunk)
            else:
                time.sleep(0.01)

        hint = f" (ignored non-protocol lines: {ignored[-2:]})" if ignored else ""
        raise MoinkTransportError(f"等待设备响应超时 ({timeout:.1f}s){hint}")

    def _drain_input(self) -> None:
        ser = self._require_stream()
        self._rx_buf.clear()
        try:
            ser.reset_input_buffer()
        except Exception:
            pass

    def ping(self, timeout: float = 2.0) -> Dict[str, str]:
        """Query device status over USB."""
        self._require_stream()
        self._drain_input()
        self._safe_write(build_usb_cmd(CMD_PING))
        self._safe_flush()
        rep = self._read_reply(timeout=timeout)
        if rep.get("status") != "PONG":
            raise MoinkTransportError(f"Unexpected PING reply: {rep.get('raw')}")
        return rep

    def push_frame(
        self,
        frame: bytes,
        wait_done: bool = False,
        busy_retries: int = 6,
        busy_retry_delay: float = 5.0,
        display_timeout: float = 65.0,
    ) -> Dict[str, str]:
        """Push a validated 106,000-byte MoInk frame over USB."""
        if len(frame) != FRAME_TOTAL_LEN:
            raise ValueError(f"Frame must be {FRAME_TOTAL_LEN} bytes, got {len(frame)}")
        parse_frame_header(frame[:FRAME_HDR_LEN])

        self._require_stream()
        hdr = frame[:FRAME_HDR_LEN]
        payload = frame[FRAME_HDR_LEN:]

        attempt = 0
        while True:
            self._drain_input()
            self._safe_write(build_usb_cmd(CMD_FRAME) + hdr)
            self._safe_flush()

            rep = self._read_reply(timeout=5.0)
            status = rep.get("status")
            if status == "READY":
                break
            if status == "ERR" and rep.get("detail", "").startswith("busy"):
                attempt += 1
                if attempt <= busy_retries:
                    time.sleep(busy_retry_delay)
                    continue
                raise MoinkBusyError(f"设备正在刷屏，重试 {busy_retries} 次仍忙")
            raise MoinkTransportError(f"设备拒绝帧头: {rep.get('raw')}")

        mv = memoryview(payload)
        for off in range(0, len(payload), self.chunk_size):
            self._safe_write(mv[off : off + self.chunk_size].tobytes())
            if self.chunk_delay > 0:
                time.sleep(self.chunk_delay)
        self._safe_flush()

        rep_ok = self._read_reply(timeout=10.0)
        if rep_ok.get("status") != "OK":
            raise MoinkTransportError(f"传图失败: {rep_ok.get('raw')}")

        if wait_done:
            self.wait_display_idle(timeout=display_timeout)
        return rep_ok

    def wait_display_idle(self, timeout: float = 65.0, poll_interval: float = 1.5) -> Dict[str, str]:
        """Poll PING until disp=0 and verify disp_err == 0."""
        deadline = time.monotonic() + timeout
        time.sleep(0.3)
        last: Dict[str, str] = {}
        while time.monotonic() < deadline:
            last = self.ping(timeout=2.0)
            if last.get("disp") == "0":
                err = last.get("disp_err", "0")
                if err not in ("", "0"):
                    raise MoinkTransportError(f"设备刷屏失败 (disp_err={err}): {last.get('raw')}")
                return last
            time.sleep(poll_interval)
        raise MoinkTransportError(f"等待刷屏完成超时 ({timeout:.0f}s): {last}")

    def configure(
        self,
        panel: Optional[int] = None,
        vrot: Optional[int] = None,
        preset: Optional[int] = None,
        mark_setup_done: bool = False,
    ) -> Dict[str, str]:
        """Update panel (0=A0, 1=A1), vrot (0/1), and/or gpio_preset (0/1/2) over USB."""
        self._require_stream()
        self._drain_input()
        a0 = ARG_KEEP if panel is None else (panel & 0x7F)
        if mark_setup_done:
            a0 = (a0 & 0x7F) | 0x80 if panel is not None else 0xFE
        a1 = ARG_KEEP if vrot is None else (1 if vrot else 0)
        a2 = ARG_KEEP if preset is None else (preset & 0xFF)
        self._safe_write(build_usb_cmd(CMD_CONFIG, a0, a1, a2))
        self._safe_flush()
        rep = self._read_reply(timeout=3.0)
        if rep.get("status") != "OK":
            raise MoinkTransportError(f"配置失败: {rep.get('raw')}")
        return rep

    def clear_ghosting(self, cycles: int = 2) -> Dict[str, str]:
        """Trigger asynchronous e-ink ghosting clean cycles (1..4)."""
        self._require_stream()
        self._drain_input()
        c = max(1, min(4, int(cycles)))
        self._safe_write(build_usb_cmd(CMD_CLEAR, c))
        self._safe_flush()
        rep = self._read_reply(timeout=3.0)
        if rep.get("status") != "OK":
            raise MoinkTransportError(f"清残影失败: {rep.get('raw')}")
        return rep

    def set_ble_pin(self, pin: Optional[int]) -> Dict[str, str]:
        """Set 6-digit BLE Passkey (Mode B) or pass None to switch back to Mode A (Just Works)."""
        self._require_stream()
        self._drain_input()
        if pin is None:
            self._safe_write(build_usb_cmd(CMD_BLESEC, BLESEC_CLEAR_PIN))
        else:
            if not (0 <= int(pin) <= 999999):
                raise ValueError("BLE PIN 必须是 6 位数字 (000000..999999)")
            self._safe_write(build_usb_cmd(CMD_BLESEC, BLESEC_SET_PIN) + struct.pack(">I", int(pin)))
        self._safe_flush()
        rep = self._read_reply(timeout=3.0)
        if rep.get("status") != "OK":
            raise MoinkTransportError(f"设置 BLE 安全模式失败: {rep.get('raw')}")
        return rep

    def ble_unpair(self) -> Dict[str, str]:
        """Clear stored BLE bond (unlock for pairing a new Mac)."""
        self._require_stream()
        self._drain_input()
        self._safe_write(build_usb_cmd(CMD_BLESEC, BLESEC_UNPAIR))
        self._safe_flush()
        rep = self._read_reply(timeout=3.0)
        if rep.get("status") != "OK":
            raise MoinkTransportError(f"清除 BLE 绑定失败: {rep.get('raw')}")
        return rep

    def reboot(self) -> Dict[str, str]:
        """Request safe desk_power_restart() (holds self-lock level across 100ms deep sleep)."""
        self._require_stream()
        self._drain_input()
        self._safe_write(build_usb_cmd(CMD_REBOOT))
        self._safe_flush()
        rep = self._read_reply(timeout=3.0)
        if rep.get("status") != "OK":
            raise MoinkTransportError(f"重启请求失败: {rep.get('raw')}")
        return rep


class MockMoinkStream:
    """In-memory mock of the ESP32-C3 MOUS firmware for offline end-to-end testing."""

    def __init__(
        self,
        panel: int = 1,
        preset: int = 2,
        vrot: int = 0,
        inject_log_noise: bool = True,
        busy_once: bool = False,
        disp_err: int = 0,
    ) -> None:
        self.panel = panel
        self.preset = preset
        self.vrot = vrot
        self.setup_done = 1
        self.ble_pin: Optional[int] = None
        self.bonded = 1
        self.inject_log_noise = inject_log_noise
        self.busy_remaining = 1 if busy_once else 0
        self.disp = 0
        self.disp_err = disp_err
        self.received_frames: List[bytes] = []
        self.reboot_count = 0
        self.clear_cycles: List[int] = []

        self._tx_to_host = bytearray()
        self._rx_from_host = bytearray()
        self._state = "CMD"
        self._cur_hdr: Optional[bytes] = None
        self._expect_len = 0
        self._expect_crc = 0

    def _emit(self, line: str) -> None:
        if self.inject_log_noise:
            self._tx_to_host.extend(b"E (1234) diag: simulated stray log\r\n")
        self._tx_to_host.extend((line + "\n").encode("utf-8"))

    def write(self, data: bytes) -> int:
        self._rx_from_host.extend(data)
        self._process()
        return len(data)

    def _process(self) -> None:
        while True:
            if self._state == "CMD":
                idx = self._rx_from_host.find(USB_MAGIC)
                if idx < 0:
                    if len(self._rx_from_host) > 3:
                        del self._rx_from_host[:-3]
                    return
                if idx > 0:
                    del self._rx_from_host[:idx]
                if len(self._rx_from_host) < 8:
                    return
                cmd = self._rx_from_host[4]
                a0, a1, a2 = self._rx_from_host[5], self._rx_from_host[6], self._rx_from_host[7]
                if cmd == CMD_FRAME:
                    if len(self._rx_from_host) < 8 + FRAME_HDR_LEN:
                        return
                    hdr = bytes(self._rx_from_host[8 : 8 + FRAME_HDR_LEN])
                    del self._rx_from_host[: 8 + FRAME_HDR_LEN]
                    self._handle_frame_hdr(hdr)
                elif cmd == CMD_BLESEC and a0 == BLESEC_SET_PIN:
                    if len(self._rx_from_host) < 12:
                        return
                    pin = struct.unpack(">I", bytes(self._rx_from_host[8:12]))[0]
                    del self._rx_from_host[:12]
                    if pin > 999999:
                        self._emit("MOINK_USB ERR bad_pin")
                    else:
                        self.ble_pin = pin
                        self.bonded = 0
                        self._emit("MOINK_USB OK ble_sec=pin bonded=0")
                else:
                    del self._rx_from_host[:8]
                    self._handle_simple_cmd(cmd, a0, a1, a2)
            elif self._state == "PAYLOAD":
                if len(self._rx_from_host) < self._expect_len:
                    return
                payload = bytes(self._rx_from_host[: self._expect_len])
                del self._rx_from_host[: self._expect_len]
                self._state = "CMD"
                got_crc = crc16_ccitt_false(payload)
                if got_crc != self._expect_crc:
                    self._emit(f"MOINK_USB ERR crc got={got_crc:04X} want={self._expect_crc:04X}")
                else:
                    assert self._cur_hdr is not None
                    self.received_frames.append(self._cur_hdr + payload)
                    self._emit(f"MOINK_USB OK bytes={len(payload)} crc={got_crc:04X}")

    def _handle_frame_hdr(self, hdr: bytes) -> None:
        try:
            info = parse_frame_header(hdr)
        except ValueError:
            self._emit("MOINK_USB ERR bad_header")
            return
        if self.busy_remaining > 0:
            self.busy_remaining -= 1
            self._emit("MOINK_USB ERR busy")
            return
        self._cur_hdr = hdr
        self._expect_len = info["length"]
        self._expect_crc = info["crc"]
        self._state = "PAYLOAD"
        self._emit("MOINK_USB READY")

    def _handle_simple_cmd(self, cmd: int, a0: int, a1: int, a2: int) -> None:
        if cmd == CMD_PING:
            pname = "A1" if self.panel == 1 else "A0"
            sec = "pin" if self.ble_pin is not None else "just_works"
            self._emit(
                f"MOINK_USB PONG ver=R1.4.4-desk api=2 panel={pname} preset={self.preset} "
                f"vrot={self.vrot} disp={self.disp} disp_err={self.disp_err} bat_mv=4120 "
                f"heap=145000 usb=1 ble=1 ble_sec={sec} bonded={self.bonded}"
            )
        elif cmd == CMD_BLESEC:
            if a0 == BLESEC_CLEAR_PIN:
                self.ble_pin = None
                self.bonded = 0
                self._emit("MOINK_USB OK ble_sec=just_works bonded=0")
            elif a0 == BLESEC_UNPAIR:
                self.bonded = 0
                sec = "pin" if self.ble_pin is not None else "just_works"
                self._emit(f"MOINK_USB OK ble_sec={sec} bonded=0")
            else:
                self._emit("MOINK_USB ERR bad_subcmd")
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
        elif cmd == CMD_CLEAR:
            self.clear_cycles.append(a0)
            self._emit(f"MOINK_USB OK clearing cycles={a0}")
        elif cmd == CMD_REBOOT:
            self.reboot_count += 1
            self._emit("MOINK_USB OK rebooting")
        else:
            self._emit("MOINK_USB ERR unknown_cmd")

    def flush(self) -> None:
        pass

    def read(self, size: int = 1) -> bytes:
        if not self._tx_to_host:
            return b""
        n = min(size, len(self._tx_to_host))
        out = bytes(self._tx_to_host[:n])
        del self._tx_to_host[:n]
        return out

    def reset_input_buffer(self) -> None:
        self._tx_to_host.clear()

    def close(self) -> None:
        pass
