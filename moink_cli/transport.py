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

from .base_client import (
    BaseMoinkClient,
    MoinkBusyError,
    MoinkDeviceNotFoundError,
    MoinkTransportError,
)
from .protocol import (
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


class MoinkUSBClient(BaseMoinkClient):
    """High-level client speaking the MOUS protocol over ESP32-C3 USB-Serial/JTAG."""

    transport_name = "usb"

    def __init__(
        self,
        port: Optional[str] = None,
        baudrate: int = 115200,
        stream: Optional[ByteStream] = None,
        chunk_size: int = 1024,
        chunk_delay: float = 0.0,
        device_id: Optional[str] = None,
    ) -> None:
        self._port_arg = port
        self.port: Optional[str] = port
        self.baudrate = baudrate
        self._external_stream = stream
        self._ser: Optional[ByteStream] = stream
        self.chunk_size = chunk_size
        self.chunk_delay = chunk_delay
        self._rx_buf = bytearray()
        self._initial_device_id = device_id
        self._device_id = device_id
        self._wp_supported = None

    def open(self) -> "MoinkUSBClient":
        if self._ser is not None:
            return self
        self._reset_session_state()
        self._device_id = self._initial_device_id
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
        self._reset_session_state()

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

    def _send_ctrl(self, cmd_bytes: bytes, timeout: float = 4.0) -> Dict[str, str]:
        self._require_stream()
        self._drain_input()
        self._safe_write(cmd_bytes)
        self._safe_flush()
        return self._read_reply(timeout=timeout)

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
        """Push a validated 106,000-byte MoInk frame over USB (live display or wallpaper store)."""
        if len(frame) != FRAME_TOTAL_LEN:
            raise ValueError(f"Frame must be {FRAME_TOTAL_LEN} bytes, got {len(frame)}")
        parse_frame_header(frame[:FRAME_HDR_LEN])

        self._require_stream()
        if save_wallpaper:
            self._ensure_wallpaper_ready()
        hdr = frame[:FRAME_HDR_LEN]
        payload = frame[FRAME_HDR_LEN:]
        a0 = FRAME_TARGET_WALLPAPER if save_wallpaper else FRAME_TARGET_LIVE
        a1 = 1 if (save_wallpaper and show_wallpaper) else 0

        attempt = 0
        while True:
            self._drain_input()
            self._safe_write(build_usb_cmd(CMD_FRAME, a0, a1) + hdr)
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
            if status == "ERR" and rep.get("detail", "").startswith("store_full"):
                raise MoinkTransportError(
                    f"设备壁纸库已满（最多 {WP_MAX_SLOTS} 张），请先用 `moink wp rm <槽号>` 或 `moink wp clear` 清理后再上传"
                )
            raise MoinkTransportError(f"设备拒绝帧头: {rep.get('raw')}")

        mv = memoryview(payload)
        for off in range(0, len(payload), self.chunk_size):
            self._safe_write(mv[off : off + self.chunk_size].tobytes())
            if self.chunk_delay > 0:
                time.sleep(self.chunk_delay)
        self._safe_flush()

        rep_ok = self._read_reply(timeout=12.0)
        if rep_ok.get("status") != "OK":
            if rep_ok.get("detail", "").startswith("store_full"):
                raise MoinkTransportError(
                    f"设备壁纸库已满（最多 {WP_MAX_SLOTS} 张），请先删除旧壁纸后再上传"
                )
            raise MoinkTransportError(f"传图失败: {rep_ok.get('raw')}")

        if save_wallpaper:
            self._validate_wallpaper_save_reply(rep_ok, expected_show=show_wallpaper)

        if wait_done and (not save_wallpaper or rep_ok.get("show") == "1"):
            self.wait_display_idle(timeout=display_timeout)
        return rep_ok
