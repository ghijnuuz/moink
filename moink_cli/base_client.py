"""Shared base client and exceptions for USB & BLE transports."""

from __future__ import annotations

import struct
import time
from typing import Dict, Optional, Tuple

from .protocol import (
    ARG_KEEP,
    BLESEC_CLEAR_PIN,
    BLESEC_SET_PIN,
    BLESEC_UNPAIR,
    CMD_BLESEC,
    CMD_CLEAR,
    CMD_CONFIG,
    CMD_PING,
    CMD_REBOOT,
    CMD_WALLPAPER,
    WP_KEEP_U32,
    WP_MAX_SEC,
    WP_MAX_SLOTS,
    WP_MIN_SEC,
    WP_SLOT_NEXT,
    WP_SUB_CLEAR,
    WP_SUB_CONFIG,
    WP_SUB_DELETE,
    WP_SUB_SHOW,
    build_usb_cmd,
)


class MoinkTransportError(RuntimeError):
    """Base error for USB / BLE communication with MoInk."""


class MoinkDeviceNotFoundError(MoinkTransportError):
    """No MoInk USB or BLE device was found."""


class MoinkBusyError(MoinkTransportError):
    """Device is currently refreshing the e-ink panel."""


def is_valid_device_id(dev_id: Optional[str]) -> bool:
    """Validate 4-character chip ID suffix (e.g. 'A1B2', 'DESK', 'M001')."""
    return bool(dev_id and len(dev_id) == 4 and dev_id.isascii() and dev_id.isalnum())


def validate_wallpaper_slot(slot: int) -> int:
    """Strictly validate logical wallpaper slot index 0..WP_MAX_SLOTS-1 (never wrap & 0xFF)."""
    if isinstance(slot, bool) or not isinstance(slot, int):
        raise ValueError(f"壁纸槽号必须为整数 0..{WP_MAX_SLOTS - 1}，收到: {slot!r}")
    if not (0 <= slot < WP_MAX_SLOTS):
        raise ValueError(f"壁纸槽号越界：必须为 0..{WP_MAX_SLOTS - 1}，收到: {slot}")
    return slot


def _require_fields(rep: Dict[str, str], fields: Tuple[str, ...], context: str) -> None:
    missing = [f for f in fields if f not in rep or rep[f] == ""]
    if missing:
        raise MoinkTransportError(
            f"{context}响应缺少必要字段 {missing}（可能被截断或固件版本过旧）: {rep.get('raw')}"
        )


def _require_bit(rep: Dict[str, str], field: str, context: str) -> None:
    if rep.get(field) not in ("0", "1"):
        raise MoinkTransportError(
            f"{context}响应字段 {field}={rep.get(field)!r} 非法（可能被截断）: {rep.get('raw')}"
        )


def _is_valid_tag64(val: Optional[str]) -> bool:
    if not val or len(val) != 16:
        return False
    try:
        int(val, 16)
        return True
    except ValueError:
        return False


def _require_int_str(rep: Dict[str, str], field: str, context: str) -> int:
    val = rep.get(field, "")
    try:
        return int(val)
    except ValueError as exc:
        raise MoinkTransportError(
            f"{context}响应字段 {field}={val!r} 非整数（可能被截断）: {rep.get('raw')}"
        ) from exc


class BaseMoinkClient:
    """Transport-agnostic MOUS command layer shared by MoinkUSBClient and MoinkBLEClient."""

    transport_name: str = "base"
    _device_id: Optional[str] = None
    _wp_supported: Optional[bool] = None

    def _reset_session_state(self) -> None:
        """Clear connection-scoped capabilities and handshake ID on close/reopen."""
        self._device_id = None
        self._wp_supported = None

    @property
    def device_id(self) -> Optional[str]:
        """Return verified hardware chip ID learned from device handshake (never guessed from BLE label)."""
        if is_valid_device_id(self._device_id):
            return self._device_id
        return None

    def _record_device_id(self, reply: Dict[str, str]) -> None:
        dev_id = reply.get("id")
        if dev_id is not None:
            if not is_valid_device_id(dev_id):
                raise MoinkTransportError(f"设备 ID 格式不完整或被截断: {reply.get('raw')}")
            self._device_id = dev_id

    def _record_capabilities(self, status_reply: Dict[str, str]) -> None:
        if "ver" in status_reply or "api" in status_reply:
            self._wp_supported = ("wp_cnt" in status_reply and "wp_idle" in status_reply)

    def _ensure_wallpaper_ready(self) -> None:
        if self._wp_supported is not True:
            self.ensure_wallpaper_support()

    @staticmethod
    def _validate_wallpaper_save_reply(rep: Dict[str, str], *, expected_show: bool) -> None:
        """Strictly verify wallpaper save OK payload (slot bounds, wp_cnt bounds, actual show flag)."""
        _require_fields(rep, ("slot", "wp_cnt", "show"), "保存壁纸")
        slot_i = _require_int_str(rep, "slot", "保存壁纸")
        cnt_i = _require_int_str(rep, "wp_cnt", "保存壁纸")
        _require_bit(rep, "show", "保存壁纸")
        if not (0 <= slot_i < cnt_i <= WP_MAX_SLOTS):
            raise MoinkTransportError(
                f"设备返回了非法壁纸槽位范围 (slot={slot_i}, wp_cnt={cnt_i}): {rep.get('raw')}"
            )
        if not expected_show and rep.get("show") != "0":
            raise MoinkTransportError(
                f"设备保存壁纸的显示状态与请求不符 (got show={rep.get('show')}, want 0): {rep.get('raw')}"
            )

    def open(self) -> "BaseMoinkClient":
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def __enter__(self) -> "BaseMoinkClient":
        return self.open()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _send_ctrl(self, cmd_bytes: bytes, timeout: float = 4.0) -> Dict[str, str]:
        raise NotImplementedError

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
        raise NotImplementedError

    def ping(self, timeout: float = 2.0, *, keepalive: bool = False) -> Dict[str, str]:
        """Query device status (or send lightweight keepalive when keepalive=True)."""
        rep = self._send_ctrl(build_usb_cmd(CMD_PING, 1 if keepalive else 0), timeout=timeout)
        if rep.get("status") != "PONG":
            raise MoinkTransportError(f"Unexpected PING reply: {rep.get('raw')}")
        if keepalive:
            _require_fields(rep, ("id", "disp", "disp_err", "wp_act", "live"), "保活 PING")
            _require_bit(rep, "disp", "保活 PING")
            _require_int_str(rep, "disp_err", "保活 PING")
            _require_bit(rep, "wp_act", "保活 PING")
            _require_bit(rep, "live", "保活 PING")
            if "tag" in rep and not _is_valid_tag64(rep.get("tag")):
                raise MoinkTransportError(f"保活 PING 响应 tag 字段被截断或非法: {rep.get('raw')}")
            self._record_device_id(rep)
        else:
            _require_fields(rep, ("ver", "api", "panel", "disp"), "状态查询 PING")
            if "tag" in rep and not _is_valid_tag64(rep.get("tag")):
                raise MoinkTransportError(f"状态查询 PING 响应 tag 字段非法: {rep.get('raw')}")
            if "id" in rep:
                self._record_device_id(rep)
            self._record_capabilities(rep)
        return rep

    def ensure_wallpaper_support(self) -> Dict[str, str]:
        """Verify device firmware supports offline wallpapers before sending target F frames."""
        status = self.ping(timeout=4.0, keepalive=False)
        if not self._wp_supported:
            raise MoinkTransportError(
                "当前设备固件不支持空闲壁纸功能（状态缺少 wp_cnt/wp_idle），"
                "请先编译并刷入最新 moink_desk 固件后再执行壁纸操作。"
            )
        return status

    def save_wallpaper(
        self,
        frame: bytes,
        *,
        show: bool = False,
        wait_done: bool = False,
        display_timeout: float = 65.0,
    ) -> Dict[str, str]:
        """Store a 106,000-byte frame into the device's 8-slot offline wallpaper partition."""
        return self.push_frame(
            frame,
            wait_done=wait_done,
            display_timeout=display_timeout,
            save_wallpaper=True,
            show_wallpaper=show,
        )

    def configure_wallpaper(
        self,
        *,
        idle_s: Optional[int] = None,
        rotate_s: Optional[int] = None,
    ) -> Dict[str, str]:
        """Configure idle wallpaper timeout (0=off) and rotation interval (0=off, default 1800s)."""
        for label, val in (("idle_s", idle_s), ("rotate_s", rotate_s)):
            if val is not None and val != 0 and not (WP_MIN_SEC <= int(val) <= WP_MAX_SEC):
                raise ValueError(f"{label} 必须为 0（关闭）或 {WP_MIN_SEC}..{WP_MAX_SEC} 秒")
        i_val = WP_KEEP_U32 if idle_s is None else int(idle_s)
        r_val = WP_KEEP_U32 if rotate_s is None else int(rotate_s)
        cmd = build_usb_cmd(CMD_WALLPAPER, WP_SUB_CONFIG) + struct.pack(">II", i_val, r_val)
        rep = self._send_ctrl(cmd, timeout=4.0)
        if rep.get("status") != "OK":
            if rep.get("detail", "").startswith("busy"):
                raise MoinkBusyError("设备忙，请稍后再试")
            raise MoinkTransportError(f"配置空闲壁纸失败: {rep.get('raw')}")
        _require_fields(rep, ("wp_idle", "wp_rot", "wp_cnt"), "配置空闲壁纸")
        return rep

    def show_wallpaper(
        self,
        slot: Optional[int] = None,
        *,
        wait_done: bool = False,
        display_timeout: float = 65.0,
    ) -> Dict[str, str]:
        """Display stored wallpaper at `slot` (0..7) or advance to next slot when slot is None."""
        s_arg = WP_SLOT_NEXT if slot is None else validate_wallpaper_slot(slot)
        rep = self._send_ctrl(build_usb_cmd(CMD_WALLPAPER, WP_SUB_SHOW, s_arg), timeout=4.0)
        if rep.get("status") != "OK":
            det = rep.get("detail", "")
            if det.startswith("empty"):
                raise MoinkTransportError("壁纸库为空，请先用 `moink wp add <图片>` 上传壁纸")
            if det.startswith("bad_slot"):
                raise MoinkTransportError(f"壁纸槽号越界: {slot}")
            if det.startswith("busy"):
                raise MoinkBusyError("设备正在刷屏，请稍后再试")
            raise MoinkTransportError(f"切换壁纸失败: {rep.get('raw')}")
        _require_fields(rep, ("slot", "wp_cnt"), "切换壁纸")
        if wait_done:
            self.wait_display_idle(timeout=display_timeout)
        return rep

    def delete_wallpaper(self, slot: int) -> Dict[str, str]:
        """Delete wallpaper at logical slot index (0..7)."""
        s_arg = validate_wallpaper_slot(slot)
        rep = self._send_ctrl(build_usb_cmd(CMD_WALLPAPER, WP_SUB_DELETE, s_arg), timeout=6.0)
        if rep.get("status") != "OK":
            det = rep.get("detail", "")
            if det.startswith("bad_slot"):
                raise MoinkTransportError(f"壁纸槽号不存在: {slot}")
            if det.startswith("busy"):
                raise MoinkBusyError("设备忙，请稍后再试")
            raise MoinkTransportError(f"删除壁纸失败: {rep.get('raw')}")
        _require_fields(rep, ("deleted", "wp_cnt"), "删除壁纸")
        return rep

    def clear_wallpapers(self) -> Dict[str, str]:
        """Clear all stored wallpapers (metadata-only, zero flash erase)."""
        rep = self._send_ctrl(build_usb_cmd(CMD_WALLPAPER, WP_SUB_CLEAR), timeout=6.0)
        if rep.get("status") != "OK":
            if rep.get("detail", "").startswith("busy"):
                raise MoinkBusyError("设备忙，请稍后再试")
            raise MoinkTransportError(f"清空壁纸失败: {rep.get('raw')}")
        _require_fields(rep, ("wp_cnt",), "清空壁纸")
        return rep

    def wait_display_idle(self, timeout: float = 65.0, poll_interval: float = 1.5) -> Dict[str, str]:
        """Poll PING until disp=0 and verify disp_err == 0."""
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

    def configure(
        self,
        panel: Optional[int] = None,
        vrot: Optional[int] = None,
        preset: Optional[int] = None,
        mark_setup_done: bool = False,
    ) -> Dict[str, str]:
        """Update panel (0=A0, 1=A1), vrot (0/1), and/or gpio_preset (0/1/2)."""
        a0 = ARG_KEEP if panel is None else (panel & 0x7F)
        if mark_setup_done:
            a0 = (a0 & 0x7F) | 0x80 if panel is not None else 0xFE
        a1 = ARG_KEEP if vrot is None else (1 if vrot else 0)
        a2 = ARG_KEEP if preset is None else (preset & 0xFF)
        rep = self._send_ctrl(build_usb_cmd(CMD_CONFIG, a0, a1, a2), timeout=4.0)
        if rep.get("status") != "OK":
            detail = rep.get("detail", "")
            if detail.startswith("busy"):
                raise MoinkBusyError("设备忙，请稍后再试")
            if detail.startswith("hw_fixed"):
                raise MoinkTransportError(
                    "R1.5.0+ 固件硬件引脚已在编译期固定，无法运行时修改 --preset；"
                    "如需更换硬件版本请刷入对应的 moink_desk_<hw> 固件"
                )
            raise MoinkTransportError(f"配置失败: {rep.get('raw')}")
        _require_fields(rep, ("panel", "vrot", "preset", "reboot_needed"), "配置硬件")
        return rep

    def clear_ghosting(self, cycles: int = 2) -> Dict[str, str]:
        """Trigger asynchronous e-ink ghosting clean cycles (1..4)."""
        c = max(1, min(4, int(cycles)))
        rep = self._send_ctrl(build_usb_cmd(CMD_CLEAR, c), timeout=4.0)
        if rep.get("status") != "OK":
            if rep.get("detail", "").startswith("busy"):
                raise MoinkBusyError("设备正在刷屏，请稍后再试")
            raise MoinkTransportError(f"清残影失败: {rep.get('raw')}")
        _require_fields(rep, ("cycles",), "清残影")
        return rep

    def set_ble_pin(self, pin: Optional[int]) -> Dict[str, str]:
        """Set 6-digit BLE Passkey (Mode B) or pass None to switch back to Mode A (Just Works)."""
        if pin is None:
            cmd = build_usb_cmd(CMD_BLESEC, BLESEC_CLEAR_PIN)
        else:
            if not (0 <= int(pin) <= 999999):
                raise ValueError("BLE PIN 必须是 6 位数字 (000000..999999)")
            cmd = build_usb_cmd(CMD_BLESEC, BLESEC_SET_PIN) + struct.pack(">I", int(pin))
        rep = self._send_ctrl(cmd, timeout=4.0)
        if rep.get("status") != "OK":
            if rep.get("detail", "").startswith("busy"):
                raise MoinkBusyError("设备忙，请稍后再试")
            raise MoinkTransportError(f"设置 BLE 安全模式失败: {rep.get('raw')}")
        _require_fields(rep, ("ble_sec", "bonded"), "设置 BLE 安全模式")
        return rep

    def ble_unpair(self) -> Dict[str, str]:
        """Clear stored BLE bond (unlock for pairing a new Mac)."""
        rep = self._send_ctrl(build_usb_cmd(CMD_BLESEC, BLESEC_UNPAIR), timeout=4.0)
        if rep.get("status") != "OK":
            if rep.get("detail", "").startswith("busy"):
                raise MoinkBusyError("设备忙，请稍后再试")
            raise MoinkTransportError(f"清除 BLE 绑定失败: {rep.get('raw')}")
        _require_fields(rep, ("ble_sec", "bonded"), "清除 BLE 绑定")
        return rep

    def reboot(self) -> Dict[str, str]:
        """Request safe desk_power_restart() (timeout covers full 5s firmware quiesce window)."""
        rep = self._send_ctrl(build_usb_cmd(CMD_REBOOT), timeout=8.0)
        if rep.get("status") != "OK":
            if rep.get("detail", "").startswith("busy"):
                raise MoinkBusyError("设备忙（停机等待超时或已有重启在进行），请稍后再试")
            raise MoinkTransportError(f"重启请求失败: {rep.get('raw')}")
        return rep
