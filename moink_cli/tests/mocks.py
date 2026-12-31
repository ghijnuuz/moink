"""In-memory mock firmware implementations for offline USB & BLE tests."""

from __future__ import annotations

import struct
from typing import Any, Callable, List, Optional, Tuple

from moink_cli.protocol import (
    ARG_KEEP,
    BLE_CHR_CTRL_UUID,
    BLE_CHR_DATA_UUID,
    BLE_CHR_INFO_UUID,
    BLE_CHR_STATUS_UUID,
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
    CMD_WALLPAPER,
    FRAME_HDR_LEN,
    FRAME_TARGET_WALLPAPER,
    USB_MAGIC,
    WP_KEEP_U32,
    WP_MAX_SEC,
    WP_MAX_SLOTS,
    WP_MIN_SEC,
    WP_SLOT_NEXT,
    WP_SUB_CLEAR,
    WP_SUB_CONFIG,
    WP_SUB_DELETE,
    WP_SUB_SHOW,
    crc16_ccitt_false,
    frame_tag64_hex,
    parse_frame_header,
)

_MOCK_ID_COUNTER = 0


def _next_mock_device_id() -> str:
    global _MOCK_ID_COUNTER
    _MOCK_ID_COUNTER += 1
    return f"M{_MOCK_ID_COUNTER:03X}"


class MockMoinkCore:
    """Shared in-memory MoInk Desk firmware state machine matching src/store.c & src/desk_*.c."""

    def __init__(
        self,
        *,
        panel: int = 1,
        preset: int = 2,
        vrot: int = 0,
        busy_once: bool = False,
        disp_err: int = 0,
        device_id: Optional[str] = None,
        legacy_no_wallpaper: bool = False,
        hw: Optional[str] = None,
        has_lock: Optional[int] = None,
    ) -> None:
        self.device_id = device_id or _next_mock_device_id()
        self.legacy_no_wallpaper = legacy_no_wallpaper
        self.hw = hw
        if has_lock is not None:
            self.has_lock: Optional[int] = has_lock
        elif hw is not None:
            self.has_lock = 0 if hw in ("fly", "board_new") else 1
        else:
            self.has_lock = None
        self.panel = panel
        if hw is not None and preset == 2:
            self.preset = 0 if hw == "fly" else (1 if hw.startswith("fpc_") else 2)
        else:
            self.preset = preset
        self.vrot = vrot
        self.setup_done = 1
        self.ble_pin: Optional[int] = None
        self.bonded = 1
        self.busy_remaining = 1 if busy_once else 0
        self.disp = 0
        self.disp_err = disp_err
        self.received_frames: List[bytes] = []

        # Faithful src/store.c physical slots (0..7) + alive bitmap
        self._store_phys: List[Optional[bytes]] = [None] * WP_MAX_SLOTS
        self._store_alive: int = 0
        self._wp_store_cur: int = 0
        self._wp_shown_slot: int = -1
        self.live_shown: int = 0
        self.live_tag: str = "0" * 16
        self.suppress_wp_show: bool = False

        self.wp_idle = 0
        self.wp_rot = 1800
        self.keepalive_count = 0
        self.reboot_count = 0
        self.clear_cycles: List[int] = []

    def _store_count(self) -> int:
        return bin(self._store_alive).count("1")

    def _st_idx2phys(self, idx: int) -> int:
        if idx < 0:
            return -1
        rem = idx
        for i in range(WP_MAX_SLOTS):
            if not (self._store_alive & (1 << i)):
                continue
            if rem == 0:
                return i
            rem -= 1
        return -1

    def _st_find_free(self) -> int:
        last = -1
        for i in range(WP_MAX_SLOTS):
            if self._store_alive & (1 << i):
                last = i
        for i in range(last + 1, WP_MAX_SLOTS):
            if not (self._store_alive & (1 << i)):
                return i
        for i in range(0, last + 1):
            if not (self._store_alive & (1 << i)):
                return i
        return -1

    def _st_phys2idx(self, alive: int, phys: int) -> int:
        if phys < 0 or not (alive & (1 << phys)):
            return -1
        return bin(alive & ((1 << phys) - 1)).count("1")

    @property
    def wallpapers(self) -> List[bytes]:
        return [
            self._store_phys[i]
            for i in range(WP_MAX_SLOTS)
            if (self._store_alive & (1 << i)) and self._store_phys[i] is not None
        ]

    @property
    def wp_act(self) -> int:
        return 1 if (0 <= self._wp_shown_slot < self._store_count()) else 0

    @wp_act.setter
    def wp_act(self, val: int) -> None:
        if val:
            self._wp_shown_slot = self._wp_store_cur if self._store_count() > 0 else 0
            self.live_shown = 0
            self.live_tag = "0" * 16
        else:
            self._wp_shown_slot = -1

    @property
    def wp_cur(self) -> int:
        if self.wp_act:
            return self._wp_shown_slot
        cnt = self._store_count()
        return self._wp_store_cur if 0 <= self._wp_store_cur < cnt else 0

    def core_status_line(self, *, usb: int, mtu_chunk: Optional[int] = None) -> str:
        pname = "A1" if self.panel == 1 else "A0"
        sec = "pin" if self.ble_pin is not None else "just_works"
        mtu_part = f" mtu={mtu_chunk}" if mtu_chunk is not None else ""
        if self.legacy_no_wallpaper:
            return (
                f"MOINK_USB PONG ver=R1.4.4-desk api=2 panel={pname} preset={self.preset} "
                f"vrot={self.vrot} disp={self.disp} disp_err={self.disp_err} bat_mv=4120 "
                f"heap=145000 usb={usb} ble=1 ble_sec={sec} bonded={self.bonded}{mtu_part}"
            )
        act_flag = 1 if self._wp_shown_slot >= 0 else 0
        cur_val = (
            self._wp_shown_slot
            if (act_flag and self._wp_shown_slot < self._store_count())
            else self.wp_cur
        )
        tag_str = self.live_tag if self.live_shown else ("0" * 16)
        ver_str = "R1.5.5-desk" if self.hw is not None else "R1.4.4-desk"
        hw_part = f"hw={self.hw} has_lock={self.has_lock} " if self.hw is not None else ""
        return (
            f"MOINK_USB PONG id={self.device_id} ver={ver_str} api=2 {hw_part}panel={pname} "
            f"preset={self.preset} vrot={self.vrot} disp={self.disp} disp_err={self.disp_err} "
            f"bat_mv=4120 heap=145000 usb={usb} ble=1 ble_sec={sec} bonded={self.bonded}"
            f"{mtu_part} wp_cnt={self._store_count()} wp_cur={cur_val} "
            f"wp_act={act_flag} wp_idle={self.wp_idle} wp_rot={self.wp_rot} "
            f"live={self.live_shown} tag={tag_str}"
        )

    def core_handle_ping(
        self, a0: int, *, usb: int, mtu_chunk: Optional[int] = None
    ) -> str:
        if a0 == 1 and not self.legacy_no_wallpaper:
            self.keepalive_count += 1
            act_flag = 1 if self._wp_shown_slot >= 0 else 0
            tag_str = self.live_tag if self.live_shown else ("0" * 16)
            return (
                f"MOINK_USB PONG id={self.device_id} disp={self.disp} "
                f"disp_err={self.disp_err} wp_act={act_flag} live={self.live_shown} tag={tag_str}"
            )
        return self.core_status_line(usb=usb, mtu_chunk=mtu_chunk)

    def core_handle_config(self, a0: int, a1: int, a2: int) -> str:
        if self.hw is not None and a2 != ARG_KEEP and a2 != self.preset:
            return "MOINK_USB ERR hw_fixed"
        reboot_needed = 0
        if a0 == 0xFE:
            self.setup_done = 1
        elif a0 != ARG_KEEP:
            if a0 & 0x80:
                self.setup_done = 1
            self.panel = a0 & 0x7F
        if a1 != ARG_KEEP:
            self.vrot = 1 if a1 else 0
        if self.hw is None and a2 != ARG_KEEP:
            if a2 != self.preset:
                reboot_needed = 1
            self.preset = a2
        hw_part = f"hw={self.hw} " if self.hw is not None else ""
        return (
            f"MOINK_USB OK panel={'A1' if self.panel == 1 else 'A0'} "
            f"vrot={self.vrot} {hw_part}preset={self.preset} reboot_needed={reboot_needed}"
        )

    def core_handle_clear(self, a0: int) -> str:
        self.clear_cycles.append(a0)
        self._wp_shown_slot = -1
        self.live_shown = 0
        self.live_tag = "0" * 16
        return f"MOINK_USB OK clearing cycles={a0}"

    def core_handle_reboot(self) -> str:
        self.reboot_count += 1
        self._wp_shown_slot = -1
        self.live_shown = 0
        self.live_tag = "0" * 16
        return "MOINK_USB OK rebooting"

    def core_handle_blesec(self, subcmd: int, ext: bytes = b"") -> str:
        if subcmd == BLESEC_CLEAR_PIN:
            self.ble_pin = None
            self.bonded = 0
            return "MOINK_USB OK ble_sec=just_works bonded=0"
        if subcmd == BLESEC_SET_PIN:
            if len(ext) < 4:
                return "MOINK_USB ERR bad_pin"
            pin = struct.unpack(">I", ext[:4])[0]
            if pin > 999999:
                return "MOINK_USB ERR bad_pin"
            self.ble_pin = pin
            self.bonded = 0
            return "MOINK_USB OK ble_sec=pin bonded=0"
        if subcmd == BLESEC_UNPAIR:
            self.bonded = 0
            sec = "pin" if self.ble_pin is not None else "just_works"
            return f"MOINK_USB OK ble_sec={sec} bonded=0"
        return "MOINK_USB ERR bad_subcmd"

    def core_handle_wallpaper(
        self, subcmd: int, a1: int, ext: bytes = b""
    ) -> str:
        if self.legacy_no_wallpaper:
            return "MOINK_USB ERR unknown_cmd"
        if subcmd == WP_SUB_CONFIG:
            if len(ext) < 8:
                return "MOINK_USB ERR bad_arg"
            idle_s, rot_s = struct.unpack(">II", ext[:8])
            ni = self.wp_idle if idle_s == WP_KEEP_U32 else idle_s
            nr = self.wp_rot if rot_s == WP_KEEP_U32 else rot_s
            ok_i = (ni == 0) or (WP_MIN_SEC <= ni <= WP_MAX_SEC)
            ok_r = (nr == 0) or (WP_MIN_SEC <= nr <= WP_MAX_SEC)
            if not (ok_i and ok_r):
                return "MOINK_USB ERR bad_arg"
            self.wp_idle = ni
            self.wp_rot = nr
            return (
                f"MOINK_USB OK wp_idle={self.wp_idle} wp_rot={self.wp_rot} "
                f"wp_cnt={self._store_count()} wp_cur={self.wp_cur} wp_act={self.wp_act}"
            )
        if subcmd == WP_SUB_SHOW:
            cnt = self._store_count()
            if cnt == 0:
                return "MOINK_USB ERR empty"
            if a1 != WP_SLOT_NEXT and a1 >= WP_MAX_SLOTS:
                return "MOINK_USB ERR bad_slot"
            if a1 == WP_SLOT_NEXT:
                base = self._wp_shown_slot if (0 <= self._wp_shown_slot < cnt) else self._wp_store_cur
                target = (base + 1) % cnt
            else:
                target = a1
            if target >= cnt:
                return "MOINK_USB ERR bad_slot"
            if self.disp_err == 0:
                self._wp_store_cur = target
                self._wp_shown_slot = target
                self.live_shown = 0
                self.live_tag = "0" * 16
            return f"MOINK_USB OK slot={target} wp_cnt={cnt}"
        if subcmd == WP_SUB_DELETE:
            if a1 >= WP_MAX_SLOTS:
                return "MOINK_USB ERR bad_slot"
            phys = self._st_idx2phys(a1)
            if phys < 0:
                return "MOINK_USB ERR bad_slot"
            cur = self._wp_store_cur
            nav = self._store_alive & ~(1 << phys)
            nc = bin(nav).count("1")
            if a1 < cur:
                ncur = cur - 1
            elif a1 == cur:
                ncur = 0 if nc == 0 else (nc - 1 if cur >= nc else cur)
            else:
                ncur = cur
            if ncur < 0 or ncur >= nc:
                ncur = 0
            self._store_alive = nav
            self._wp_store_cur = ncur
            if self._wp_shown_slot >= 0:
                if a1 == self._wp_shown_slot:
                    self._wp_shown_slot = -1
                elif a1 < self._wp_shown_slot:
                    self._wp_shown_slot -= 1
            return f"MOINK_USB OK deleted={a1} wp_cnt={nc} wp_cur={ncur}"
        if subcmd == WP_SUB_CLEAR:
            self._store_alive = 0
            self._wp_store_cur = 0
            self._wp_shown_slot = -1
            return "MOINK_USB OK wp_cnt=0 wp_cur=0"
        return "MOINK_USB ERR bad_subcmd"

    def core_begin_frame(
        self, hdr: bytes, *, save_wp: bool, ready_suffix: str = ""
    ) -> Tuple[bool, str, int, int]:
        if len(hdr) != FRAME_HDR_LEN:
            return False, "MOINK_USB ERR bad_header", 0, 0
        try:
            info = parse_frame_header(hdr)
        except ValueError:
            return False, "MOINK_USB ERR bad_header", 0, 0
        eff_save = save_wp and not self.legacy_no_wallpaper
        if eff_save and self._store_count() >= WP_MAX_SLOTS:
            return False, "MOINK_USB ERR store_full", 0, 0
        if self.busy_remaining > 0:
            self.busy_remaining -= 1
            return False, "MOINK_USB ERR busy", 0, 0
        reply = f"MOINK_USB READY{ready_suffix}"
        return True, reply, info["length"], info["crc"]

    def core_finish_frame(
        self, hdr: bytes, payload: bytes, *, save_wp: bool, show_wp: bool, expect_crc: int
    ) -> str:
        got_crc = crc16_ccitt_false(payload)
        if got_crc != expect_crc:
            return f"MOINK_USB ERR crc got={got_crc:04X} want={expect_crc:04X}"
        full_frame = hdr + payload
        if save_wp and not self.legacy_no_wallpaper:
            phys = self._st_find_free()
            if phys < 0:
                return "MOINK_USB ERR store_full"
            self._store_phys[phys] = full_frame
            nav = self._store_alive | (1 << phys)
            slot = self._st_phys2idx(nav, phys)
            self._store_alive = nav
            self._wp_store_cur = slot
            if self._wp_shown_slot >= 0 and self._wp_shown_slot >= slot:
                self._wp_shown_slot += 1
            actual_show = bool(show_wp and not self.suppress_wp_show)
            if actual_show and self.disp_err == 0:
                self._wp_shown_slot = slot
                self.live_shown = 0
                self.live_tag = "0" * 16
            return (
                f"MOINK_USB OK slot={slot} wp_cnt={self._store_count()} "
                f"show={1 if actual_show else 0} bytes={len(payload)} crc={got_crc:04X}"
            )
        self.received_frames.append(full_frame)
        if self.disp_err == 0:
            self._wp_shown_slot = -1
            self.live_shown = 1
            self.live_tag = frame_tag64_hex(full_frame)
        return f"MOINK_USB OK bytes={len(payload)} crc={got_crc:04X}"


class MockMoinkStream(MockMoinkCore):
    """In-memory mock of the ESP32-C3 USB MOUS firmware for offline end-to-end testing."""

    def __init__(
        self,
        panel: int = 1,
        preset: int = 2,
        vrot: int = 0,
        inject_log_noise: bool = True,
        busy_once: bool = False,
        disp_err: int = 0,
        device_id: Optional[str] = None,
        legacy_no_wallpaper: bool = False,
        hw: Optional[str] = None,
        has_lock: Optional[int] = None,
    ) -> None:
        super().__init__(
            panel=panel,
            preset=preset,
            vrot=vrot,
            busy_once=busy_once,
            disp_err=disp_err,
            device_id=device_id,
            legacy_no_wallpaper=legacy_no_wallpaper,
            hw=hw,
            has_lock=has_lock,
        )
        self.inject_log_noise = inject_log_noise
        self._tx_to_host = bytearray()
        self._rx_from_host = bytearray()
        self._state = "CMD"
        self._cur_hdr = b""
        self._cur_save_wp = False
        self._cur_show_wp = False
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
                    save_wp = a0 == FRAME_TARGET_WALLPAPER
                    show_wp = a1 != 0
                    ok, reply, expect_len, expect_crc = self.core_begin_frame(hdr, save_wp=save_wp)
                    self._emit(reply)
                    if ok:
                        self._cur_hdr = hdr
                        self._cur_save_wp = save_wp
                        self._cur_show_wp = show_wp
                        self._expect_len = expect_len
                        self._expect_crc = expect_crc
                        self._state = "PAYLOAD"
                elif cmd == CMD_BLESEC and a0 == BLESEC_SET_PIN:
                    if len(self._rx_from_host) < 12:
                        return
                    ext = bytes(self._rx_from_host[8:12])
                    del self._rx_from_host[:12]
                    self._emit(self.core_handle_blesec(a0, ext))
                elif cmd == CMD_WALLPAPER and a0 == WP_SUB_CONFIG:
                    if len(self._rx_from_host) < 16:
                        return
                    ext = bytes(self._rx_from_host[8:16])
                    del self._rx_from_host[:16]
                    self._emit(self.core_handle_wallpaper(a0, a1, ext))
                else:
                    del self._rx_from_host[:8]
                    self._handle_simple_cmd(cmd, a0, a1, a2)
            elif self._state == "PAYLOAD":
                if len(self._rx_from_host) < self._expect_len:
                    return
                payload = bytes(self._rx_from_host[: self._expect_len])
                del self._rx_from_host[: self._expect_len]
                self._state = "CMD"
                self._emit(
                    self.core_finish_frame(
                        self._cur_hdr,
                        payload,
                        save_wp=self._cur_save_wp,
                        show_wp=self._cur_show_wp,
                        expect_crc=self._expect_crc,
                    )
                )

    def _handle_simple_cmd(self, cmd: int, a0: int, a1: int, a2: int) -> None:
        if cmd == CMD_PING:
            self._emit(self.core_handle_ping(a0, usb=1))
        elif cmd == CMD_WALLPAPER:
            self._emit(self.core_handle_wallpaper(a0, a1))
        elif cmd == CMD_BLESEC:
            self._emit(self.core_handle_blesec(a0))
        elif cmd == CMD_CONFIG:
            self._emit(self.core_handle_config(a0, a1, a2))
        elif cmd == CMD_CLEAR:
            self._emit(self.core_handle_clear(a0))
        elif cmd == CMD_REBOOT:
            self._emit(self.core_handle_reboot())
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


class MockBLEBackend(MockMoinkCore):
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
        label: Optional[str] = None,
        device_id: Optional[str] = None,
        legacy_no_wallpaper: bool = False,
        simulate_truncated_notify: bool = False,
        hw: Optional[str] = None,
        has_lock: Optional[int] = None,
    ) -> None:
        super().__init__(
            panel=panel,
            preset=preset,
            vrot=vrot,
            busy_once=busy_once,
            disp_err=disp_err,
            device_id=device_id,
            legacy_no_wallpaper=legacy_no_wallpaper,
            hw=hw,
            has_lock=has_lock,
        )
        self._mtu = mtu
        self._label = label or f"ble:MoInk-{self.device_id}"
        self.drop_seq = drop_seq
        self.simulate_truncated_notify = simulate_truncated_notify
        self.write_rsp_count = 0
        self.write_nr_count = 0
        self.last_notify_len = 0
        self.last_notify_chunks = 0

        self._notify_cb: Optional[Callable[[Any, bytearray], None]] = None
        self._rx_active = False
        self._rx_save_wp = False
        self._rx_show_wp = False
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
        payload = (line + "\n").encode("utf-8")
        self.last_notify_len = len(payload)
        max_chunk = max(20, self._mtu - 3)
        if not self._notify_cb:
            return
        if self.simulate_truncated_notify:
            frag = payload[: max_chunk - 1] + b"\n"
            self.last_notify_chunks = 1
            self._notify_cb(BLE_CHR_STATUS_UUID, bytearray(frag))
            return
        chunks = 0
        for off in range(0, len(payload), max_chunk):
            chunk = payload[off : off + max_chunk]
            chunks += 1
            self._notify_cb(BLE_CHR_STATUS_UUID, bytearray(chunk))
        self.last_notify_chunks = chunks

    async def read_gatt_char(self, uuid: str) -> bytes:
        assert uuid == BLE_CHR_INFO_UUID
        return self.core_status_line(usb=0, mtu_chunk=self._mtu - 5).encode("utf-8")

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
        ext = buf[8:]
        if cmd == CMD_PING:
            self._emit(self.core_handle_ping(a0, usb=0, mtu_chunk=self._mtu - 5))
        elif cmd == CMD_ABORT:
            self._rx_active = False
            self._emit("MOINK_USB OK aborted")
        elif cmd == CMD_FRAME:
            save_wp = a0 == FRAME_TARGET_WALLPAPER
            show_wp = a1 != 0
            ok, reply, expect_len, expect_crc = self.core_begin_frame(
                ext[:FRAME_HDR_LEN],
                save_wp=save_wp,
                ready_suffix=f" mtu={self._mtu - 5}",
            )
            self._emit(reply)
            if ok:
                self._rx_active = True
                self._rx_save_wp = save_wp
                self._rx_show_wp = show_wp
                self._cur_hdr = ext[:FRAME_HDR_LEN]
                self._buf.clear()
                self._expect_len = expect_len
                self._expect_crc = expect_crc
                self._expect_seq = 0
        elif cmd == CMD_WALLPAPER:
            self._emit(self.core_handle_wallpaper(a0, a1, ext))
        elif cmd == CMD_CONFIG:
            self._emit(self.core_handle_config(a0, a1, a2))
        elif cmd == CMD_BLESEC:
            self._emit(self.core_handle_blesec(a0, ext))
        elif cmd == CMD_CLEAR:
            self._emit(self.core_handle_clear(a0))
        elif cmd == CMD_REBOOT:
            self._emit(self.core_handle_reboot())
        else:
            self._emit("MOINK_USB ERR unknown_cmd")

    def _handle_data(self, pkt: bytes) -> None:
        if not self._rx_active:
            return
        seq = struct.unpack(">H", pkt[:2])[0]
        if self.drop_seq is not None and seq == self.drop_seq:
            self.drop_seq = None
            return
        if seq != self._expect_seq:
            self._rx_active = False
            self._emit(f"MOINK_USB ERR seq got={seq} want={self._expect_seq}")
            return
        self._buf.extend(pkt[2:])
        self._expect_seq += 1
        if len(self._buf) == self._expect_len:
            self._rx_active = False
            self._emit(
                self.core_finish_frame(
                    self._cur_hdr,
                    bytes(self._buf),
                    save_wp=self._rx_save_wp,
                    show_wp=self._rx_show_wp,
                    expect_crc=self._expect_crc,
                )
            )
