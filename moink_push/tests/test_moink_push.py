"""Unit and integration tests for moink_push (offline, zero hardware required)."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from unittest import mock

from PIL import Image

from moink_push.ble_transport import (
    MoinkBLEClient,
    create_moink_client,
)
from moink_push.collector import CustomWidget, collect_mac_snapshot
from moink_push.daemon import push_image_once, run_watch_loop
from moink_push.palette import (
    IDX_BLACK,
    IDX_RED,
    IDX_WHITE,
    IDX_YELLOW,
    PALETTE_RGB,
    RGB_BLACK,
    RGB_RED,
    RGB_WHITE,
    RGB_YELLOW,
    rgb_image_to_indices,
)
from moink_push.protocol import (
    DEV_H,
    DEV_PAYLOAD_LEN,
    DEV_W,
    FRAME_HDR_LEN,
    FRAME_TOTAL_LEN,
    PANEL_A1,
    PORTRAIT_H,
    PORTRAIT_W,
    crc16_ccitt_false,
    decode_frame_to_image,
    encode_image_to_frame,
    pack_2bpp_180,
    parse_frame_header,
    rotate_cw_90,
)
from moink_push.renderer import make_eink_preview, prepare_arbitrary_image, render_mac_dashboard
from moink_push.tests.mocks import MockBLEBackend, MockMoinkStream
from moink_push.transport import (
    ESP32C3_PID,
    ESP32C3_VID,
    MoinkBusyError,
    MoinkDeviceNotFoundError,
    MoinkTransportError,
    MoinkUSBClient,
    PortInfo,
    _make_no_reset_serial_class,
    find_moink_port,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestProtocol(unittest.TestCase):
    def test_crc16_golden_vector(self) -> None:
        self.assertEqual(crc16_ccitt_false(b"123456789"), 0x29B1)

    def test_solid_colors_2bpp(self) -> None:
        expected = {
            IDX_BLACK: 0x00,
            IDX_WHITE: 0x55,
            IDX_YELLOW: 0xAA,
            IDX_RED: 0xFF,
        }
        for idx_val, byte_val in expected.items():
            packed = pack_2bpp_180(bytes([idx_val]) * (DEV_W * DEV_H))
            self.assertEqual(len(packed), DEV_PAYLOAD_LEN)
            self.assertTrue(all(b == byte_val for b in packed))

    def test_cross_check_against_js_packfull(self) -> None:
        """Verify Python rotate_cw_90 + pack_2bpp_180 + header matches page/src/*.js bit-for-bit."""
        # Create an asymmetric 552x768 portrait pattern with all 4 colors in distinct corners
        img = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_WHITE)
        px = img.load()
        for y in range(20):
            for x in range(30):
                px[x, y] = RGB_RED  # top-left = red
        for y in range(PORTRAIT_H - 15, PORTRAIT_H):
            for x in range(PORTRAIT_W - 25, PORTRAIT_W):
                px[x, y] = RGB_YELLOW  # bottom-right = yellow
        for y in range(100, 140):
            for x in range(40, 180):
                px[x, y] = RGB_BLACK  # off-center black block

        py_frame = encode_image_to_frame(img, dither="none", panel=0, portrait=True)
        self.assertEqual(len(py_frame), FRAME_TOTAL_LEN)

        # Cross-check by invoking Node on actual MoInk page/src/10-core + 12-render + 13-pack
        idx_portrait = rgb_image_to_indices(img, dither="none")
        with tempfile.NamedTemporaryFile(suffix=".bin") as tf:
            tf.write(idx_portrait)
            tf.flush()
            js_code = f"""
const fs = require('fs');
const vm = require('vm');
const page = fs.readFileSync({json.dumps(str(REPO_ROOT / "page" / "index.dev.html"))}, 'utf8');
const m = page.match(/<script>\\r?\\n"use strict";\\r?\\n([\\s\\S]*?)\\r?\\n<\\/script>/);
const pure = m[1].slice(0, m[1].indexOf('var $ = function'));
const sb = {{ window: {{}}, console, Uint8Array, Float64Array, Int32Array, Math, JSON, Infinity, NaN, Date }};
vm.createContext(sb);
vm.runInContext(pure, sb);
const raw = new Uint8Array(fs.readFileSync({json.dumps(tf.name)}));
const rot = sb.rotateCW(raw, 552, 768);
const packed = sb.packIdx(rot);
const frame = sb.frameWithHeader(packed);
process.stdout.write(Buffer.from(frame));
"""
            js_frame = subprocess.check_output(["node", "-e", js_code])

        self.assertEqual(len(py_frame), len(js_frame))
        self.assertEqual(py_frame, js_frame, "Python frame must match MoInk JS frame byte-for-byte!")

    def test_roundtrip_encode_decode(self) -> None:
        img = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_WHITE)
        px = img.load()
        for y in range(50, 90):
            for x in range(10, 60):
                px[x, y] = RGB_RED
        for y in range(600, 650):
            for x in range(300, 420):
                px[x, y] = RGB_YELLOW
        px[0, 0] = RGB_BLACK
        px[PORTRAIT_W - 1, PORTRAIT_H - 1] = RGB_RED

        frame = encode_image_to_frame(img, dither="none", panel=PANEL_A1, portrait=True)
        decoded = decode_frame_to_image(frame, portrait=True, simulate_eink=False)
        self.assertEqual(decoded.size, img.size)
        self.assertEqual(decoded.tobytes(), img.tobytes())


class TestMockTransportAndDaemon(unittest.TestCase):
    def test_ping_config_clear_reboot_with_log_noise(self) -> None:
        mock = MockMoinkStream(panel=0, preset=0, vrot=0, inject_log_noise=True)
        cli = MoinkUSBClient(stream=mock)

        info = cli.ping()
        self.assertEqual(info["ver"], "R1.4.4-desk")
        self.assertEqual(info["panel"], "A0")
        self.assertEqual(info["preset"], "0")
        self.assertEqual(info["ble_sec"], "just_works")

        # Switch Mode A -> Mode B (6-digit PIN) -> Unpair -> Mode A
        r_pin = cli.set_ble_pin(482916)
        self.assertEqual(r_pin["ble_sec"], "pin")
        self.assertEqual(r_pin["bonded"], "0")
        self.assertEqual(mock.ble_pin, 482916)

        r_unp = cli.ble_unpair()
        self.assertEqual(r_unp["ble_sec"], "pin")
        self.assertEqual(r_unp["bonded"], "0")

        r_clr = cli.set_ble_pin(None)
        self.assertEqual(r_clr["ble_sec"], "just_works")
        self.assertIsNone(mock.ble_pin)

        rep = cli.configure(panel=1, vrot=1, preset=2, mark_setup_done=True)
        self.assertEqual(rep["panel"], "A1")
        self.assertEqual(rep["vrot"], "1")
        self.assertEqual(rep["preset"], "2")
        self.assertEqual(rep["reboot_needed"], "1")

        rep_k = cli.clear_ghosting(cycles=3)
        self.assertEqual(rep_k["status"], "OK")
        self.assertEqual(mock.clear_cycles, [3])

        rep_r = cli.reboot()
        self.assertEqual(rep_r["status"], "OK")
        self.assertEqual(mock.reboot_count, 1)

    def test_push_frame_busy_retry_and_skip_unchanged(self) -> None:
        mock = MockMoinkStream(panel=1, preset=2, inject_log_noise=True, busy_once=True)
        cli = MoinkUSBClient(stream=mock, chunk_size=2048)

        img = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_YELLOW)
        frame = encode_image_to_frame(img, dither="none", panel=PANEL_A1)
        rep = cli.push_frame(frame, wait_done=True, busy_retries=2, busy_retry_delay=0.01)
        self.assertEqual(rep["status"], "OK")
        self.assertEqual(len(mock.received_frames), 1)
        self.assertEqual(mock.received_frames[0], frame)

        # Daemon skip-unchanged test: device already shows `frame` (matching live_tag) ->
        # authoritative device `tag` skips redundant repaint with zero local cache!
        img_other = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_RED)
        r0 = push_image_once(
            img,
            skip_unchanged=True,
            client_factory=lambda: MoinkUSBClient(stream=mock),
        )
        self.assertEqual(r0["action"], "skipped")
        self.assertEqual(len(mock.received_frames), 1)

        r1 = push_image_once(
            img_other,
            skip_unchanged=True,
            client_factory=lambda: MoinkUSBClient(stream=mock),
        )
        self.assertEqual(r1["action"], "pushed")

        r2 = push_image_once(
            img_other,
            skip_unchanged=True,
            client_factory=lambda: MoinkUSBClient(stream=mock),
        )
        self.assertEqual(r2["action"], "skipped")
        self.assertEqual(len(mock.received_frames), 2)  # not pushed a 3rd time

    def test_busy_exhausted_raises(self) -> None:
        mock_stream = MockMoinkStream(busy_once=True)
        cli = MoinkUSBClient(stream=mock_stream)
        frame = encode_image_to_frame(Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_WHITE))
        with self.assertRaises(MoinkBusyError):
            cli.push_frame(frame, busy_retries=0)


class TestBLETransportAndAutoMode(unittest.TestCase):
    def test_ble_ping_config_clear_reboot_and_push_frame(self) -> None:
        backend = MockBLEBackend(panel=0, preset=0, vrot=0, mtu=247, busy_once=True)
        with MoinkBLEClient(backend=backend, window_size=16) as cli:
            info = cli.ping()
            self.assertEqual(info["ver"], "R1.4.4-desk")
            self.assertEqual(info["ble"], "1")
            self.assertEqual(info["panel"], "A0")

            rep = cli.configure(panel=1, vrot=1, preset=2, mark_setup_done=True)
            self.assertEqual(rep["panel"], "A1")
            self.assertEqual(rep["preset"], "2")
            self.assertEqual(rep["reboot_needed"], "1")

            img = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_RED)
            frame = encode_image_to_frame(img, dither="none", panel=PANEL_A1)
            rep_ok = cli.push_frame(frame, wait_done=True, busy_retries=2, busy_retry_delay=0.01)
            self.assertEqual(rep_ok["status"], "OK")
            self.assertEqual(len(backend.received_frames), 1)
            self.assertEqual(backend.received_frames[0], frame)
            # Verify windowed flow control used both WNR and periodic WWR checkpoints
            self.assertGreater(backend.write_nr_count, 300)
            self.assertGreater(backend.write_rsp_count, 20)

            rep_k = cli.clear_ghosting(cycles=2)
            self.assertEqual(rep_k["status"], "OK")
            self.assertEqual(backend.clear_cycles, [2])

            rep_pin = cli.set_ble_pin(135790)
            self.assertEqual(rep_pin["ble_sec"], "pin")
            self.assertEqual(rep_pin["bonded"], "0")
            self.assertEqual(backend.ble_pin, 135790)

            rep_a = cli.set_ble_pin(None)
            self.assertEqual(rep_a["ble_sec"], "just_works")
            self.assertIsNone(backend.ble_pin)

            rep_u = cli.ble_unpair()
            self.assertEqual(rep_u["bonded"], "0")

            rep_r = cli.reboot()
            self.assertEqual(rep_r["status"], "OK")
            self.assertEqual(backend.reboot_count, 1)

    def test_ble_detects_dropped_packet_seq_error(self) -> None:
        backend = MockBLEBackend(mtu=247, drop_seq=5)
        frame = encode_image_to_frame(Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_WHITE))
        with MoinkBLEClient(backend=backend, window_size=16) as cli:
            with self.assertRaises(MoinkTransportError) as ctx:
                cli.push_frame(frame)
            self.assertIn("seq", str(ctx.exception))

    def test_auto_mode_prefers_usb_and_falls_back_to_ble(self) -> None:
        # 1. USB present -> picks MoinkUSBClient
        with mock.patch("moink_push.ble_transport.find_moink_port", return_value="/dev/cu.usbmodem123"):
            cli = create_moink_client(via="auto")
            self.assertIsInstance(cli, MoinkUSBClient)
            self.assertEqual(cli.port, "/dev/cu.usbmodem123")

        # 2. USB absent -> falls back to MoinkBLEClient
        with mock.patch(
            "moink_push.ble_transport.find_moink_port",
            side_effect=MoinkDeviceNotFoundError("no usb"),
        ):
            cli = create_moink_client(via="auto")
            self.assertIsInstance(cli, MoinkBLEClient)

        # 3. Explicit --via usb -> stays MoinkUSBClient even without probing BLE
        cli_usb = create_moink_client(via="usb")
        self.assertIsInstance(cli_usb, MoinkUSBClient)

        # 4. Explicit --ble-name -> forces MoinkBLEClient even if USB exists
        with mock.patch("moink_push.ble_transport.find_moink_port", return_value="/dev/cu.usbmodem123"):
            cli_ble = create_moink_client(ble_name="MoInk-A1B2")
            self.assertIsInstance(cli_ble, MoinkBLEClient)

        # 5. Explicit --port -> forces MoinkUSBClient
        cli_port = create_moink_client(port="/dev/cu.usbmodem999")
        self.assertIsInstance(cli_port, MoinkUSBClient)
        self.assertEqual(cli_port.port, "/dev/cu.usbmodem999")


class TestCollectorAndRenderer(unittest.TestCase):
    def test_collect_and_render_portrait_and_landscape(self) -> None:
        snap = collect_mac_snapshot(sample_secs=0.1)
        img_p = render_mac_dashboard(snap, landscape=False)
        self.assertEqual(img_p.size, (PORTRAIT_W, PORTRAIT_H))
        # Ensure strict 4-color output
        colors = set(img_p.get_flattened_data())
        self.assertTrue(colors.issubset(set(PALETTE_RGB)), f"Non-palette colors: {colors - set(PALETTE_RGB)}")

        frame_p = encode_image_to_frame(img_p, dither="none", panel=PANEL_A1)
        hdr = parse_frame_header(frame_p[:FRAME_HDR_LEN])
        self.assertEqual(hdr["width"], DEV_W)
        self.assertEqual(hdr["height"], DEV_H)

        # Custom widgets + notes + landscape
        snap.widgets = [
            CustomWidget(title="测试", value="OK", sub="子文本", accent="yellow"),
            CustomWidget(title="提醒", value="2 条", sub="紧急", accent="red"),
        ]
        snap.notes = ["自定义便签行"]
        img_l = render_mac_dashboard(snap, landscape=True)
        self.assertEqual(img_l.size, (DEV_W, DEV_H))
        self.assertTrue(set(img_l.get_flattened_data()).issubset(set(PALETTE_RGB)))

        # Arbitrary image Atkinson dithering
        with tempfile.NamedTemporaryFile(suffix=".png") as tf:
            grad = Image.new("RGB", (300, 200))
            gpx = grad.load()
            for y in range(200):
                for x in range(300):
                    gpx[x, y] = (int(x * 255 / 299), int(y * 255 / 199), 80)
            grad.save(tf.name)
            q_img, eff = prepare_arbitrary_image(tf.name, portrait=True, fit="cover", dither="atkinson")
            self.assertEqual(q_img.size, (PORTRAIT_W, PORTRAIT_H))
            self.assertEqual(eff, "none")
            self.assertTrue(set(q_img.get_flattened_data()).issubset(set(PALETTE_RGB)))
            sim = make_eink_preview(q_img)
            self.assertEqual(sim.size, (PORTRAIT_W, PORTRAIT_H))


class TestReviewRegressions(unittest.TestCase):
    """Regression tests for every issue identified in the Codex review."""

    def test_find_moink_port_ignores_unrelated_usb_serial(self) -> None:
        unrelated = [
            PortInfo("/dev/cu.usbserial-1", 0x1A86, 0x7523, "CH340", None),
            PortInfo("/dev/cu.usbserial-2", 0x0403, 0x6001, "FTDI", None),
        ]
        with mock.patch("moink_push.transport.list_usb_ports", return_value=unrelated):
            with self.assertRaises(MoinkDeviceNotFoundError):
                find_moink_port(None)

        # Explicit --port still works even for non-Espressif UART bridges
        self.assertEqual(find_moink_port("/dev/cu.usbserial-1"), "/dev/cu.usbserial-1")

        # Multiple Espressif ports: probes MOUS and selects the verified MoInk Desk port
        multi_c3 = [
            PortInfo("/dev/cu.usbmodem-other", ESP32C3_VID, ESP32C3_PID, "Other C3", None),
            PortInfo("/dev/cu.usbmodem-moink", ESP32C3_VID, ESP32C3_PID, "MoInk Desk", None),
        ]
        with mock.patch("moink_push.transport.list_usb_ports", return_value=multi_c3), mock.patch(
            "moink_push.transport._probe_usb_moink",
            side_effect=lambda dev, timeout=0.6: dev == "/dev/cu.usbmodem-moink",
        ):
            self.assertEqual(find_moink_port(None), "/dev/cu.usbmodem-moink")

    def test_no_reset_serial_never_enters_rts1_dtr0(self) -> None:
        """Verify _NoResetSerial.open() never visits (RTS=1, DTR=0) on POSIX."""
        import fcntl
        import os
        import struct
        import termios

        if os.name == "nt":
            self.skipTest("POSIX-only ioctl test")

        # Start at macOS CDC-ACM default right after os.open(): RTS=1, DTR=1
        state = {"bits": termios.TIOCM_RTS | termios.TIOCM_DTR}
        observed = []

        def fake_ioctl(fd, req, arg=b"", mutate=False):
            if req == termios.TIOCMGET:
                return struct.pack("I", state["bits"])
            if req == termios.TIOCMSET:
                val = struct.unpack("I", arg)[0]
                state["bits"] = val
            elif req == termios.TIOCMBIS:
                val = struct.unpack("I", arg)[0]
                state["bits"] |= val
            elif req == termios.TIOCMBIC:
                val = struct.unpack("I", arg)[0]
                state["bits"] &= ~val
            else:
                return arg
            rts = bool(state["bits"] & termios.TIOCM_RTS)
            dtr = bool(state["bits"] & termios.TIOCM_DTR)
            observed.append((rts, dtr))
            return struct.pack("I", state["bits"])

        fake_attrs = [0, 0, termios.HUPCL | termios.CS8 | termios.CREAD, 0, termios.B115200, termios.B115200, [b"\x00"] * 32]
        saved_attrs = []

        def fake_tcgetattr(_fd):
            return list(fake_attrs)

        def fake_tcsetattr(_fd, _when, attrs):
            saved_attrs.append(list(attrs))
            fake_attrs[:] = attrs

        serial_cls = _make_no_reset_serial_class()
        ser = serial_cls()
        ser.port = "/dev/cu.fake-moink"
        ser.baudrate = 115200
        ser.rts = False
        ser.dtr = False

        with mock.patch("os.open", return_value=42), mock.patch("os.close"), mock.patch(
            "os.pipe", side_effect=[(101, 102), (103, 104)]
        ), mock.patch.object(serial_cls, "_reconfigure_port", autospec=True, side_effect=lambda self, force_update=False: serial_cls._update_dtr_state(self)), mock.patch(
            "termios.tcgetattr", side_effect=fake_tcgetattr
        ), mock.patch("termios.tcsetattr", side_effect=fake_tcsetattr), mock.patch(
            "termios.tcflush"
        ), mock.patch("fcntl.fcntl", return_value=0), mock.patch("fcntl.ioctl", side_effect=fake_ioctl):
            ser.open()
            ser.close()

        self.assertTrue(observed, "Expected at least one modem control ioctl")
        self.assertNotIn((True, False), observed, f"Reset state (RTS=1, DTR=0) observed: {observed}")
        self.assertEqual(observed[-1], (False, False))
        self.assertTrue(any((a[2] & termios.HUPCL) == 0 for a in saved_attrs))

    def test_wait_display_idle_raises_on_disp_err(self) -> None:
        img = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_WHITE)
        frame = encode_image_to_frame(img, dither="none", panel=PANEL_A1)

        # USB path
        usb_mock = MockMoinkStream(disp_err=-1)
        usb_cli = MoinkUSBClient(stream=usb_mock)
        with self.assertRaises(MoinkTransportError) as ctx_u:
            usb_cli.push_frame(frame, wait_done=True)
        self.assertIn("disp_err=-1", str(ctx_u.exception))

        # BLE path
        ble_mock = MockBLEBackend(disp_err=-2)
        with MoinkBLEClient(backend=ble_mock) as ble_cli:
            with self.assertRaises(MoinkTransportError) as ctx_b:
                ble_cli.push_frame(frame, wait_done=True)
            self.assertIn("disp_err=-2", str(ctx_b.exception))

    def test_per_device_tag_isolation_and_clear_invalidation(self) -> None:
        img = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_BLACK)
        mock_a = MockMoinkStream()
        mock_b = MockMoinkStream()

        # Push identical image to device A -> pushed
        ra1 = push_image_once(
            img,
            skip_unchanged=True,
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.A", stream=mock_a),
        )
        self.assertEqual(ra1["action"], "pushed")

        # Push same image to device B -> MUST NOT skip!
        rb1 = push_image_once(
            img,
            skip_unchanged=True,
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.B", stream=mock_b),
        )
        self.assertEqual(rb1["action"], "pushed")

        # Push again to device A -> skipped
        ra2 = push_image_once(
            img,
            skip_unchanged=True,
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.A", stream=mock_a),
        )
        self.assertEqual(ra2["action"], "skipped")

        # Clear ghosting on device A clears device live_tag while keeping B's live_tag intact
        mock_a.core_handle_clear(2)
        ra3 = push_image_once(
            img,
            skip_unchanged=True,
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.A", stream=mock_a),
        )
        rb2 = push_image_once(
            img,
            skip_unchanged=True,
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.B", stream=mock_b),
        )
        self.assertEqual(ra3["action"], "pushed")
        self.assertEqual(rb2["action"], "skipped")
        self.assertEqual(len(mock_a.received_frames), 2)
        self.assertEqual(len(mock_b.received_frames), 1)

    def test_watch_loop_survives_serial_and_bleak_errors(self) -> None:
        from serial import SerialException

        class FakeBleakError(Exception):
            pass

        img = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_WHITE)
        healthy = MockMoinkStream()
        calls = {"n": 0}
        logs = []

        def flaky_factory():
            calls["n"] += 1
            if calls["n"] == 1:
                raise SerialException("USB disconnected mid-transfer")
            if calls["n"] == 2:
                raise FakeBleakError("CoreBluetooth peripheral disconnected")
            if calls["n"] == 3:
                raise TimeoutError("link timed out")
            return MoinkUSBClient(port="/dev/cu.recover", stream=healthy)

        with mock.patch("moink_push.daemon.time.sleep"):
            rc = run_watch_loop(
                lambda: img,
                interval_s=1,
                max_ticks=4,
                client_factory=flaky_factory,
                log_fn=logs.append,
            )

        self.assertEqual(rc, 0)
        self.assertEqual(len(healthy.received_frames), 1)
        self.assertEqual(len(logs), 4)

    def test_package_desk_bins_rejects_non_desk_firmware(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "package_desk_bins", REPO_ROOT / "tools" / "package_desk_bins.py"
        )
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as td:
            fake_stock = Path(td) / "stock_firmware.bin"
            fake_stock.write_bytes(b"\xe9" + b"\x00" * 64 + b"MoInk R1.4.4 SoftAP")
            with self.assertRaises(RuntimeError):
                mod.verify_desk_firmware(fake_stock)

            fake_desk = Path(td) / "desk_firmware.bin"
            fake_desk.write_bytes(b"\xe9" + b"\x00" * 64 + b"MoInk Desk R1.4.4-desk")
            mod.verify_desk_firmware(fake_desk)


class TestIdleWallpaper(unittest.TestCase):
    """Tests for offline 8-slot wallpaper storage, idle timeout config, rotation, and keepalive."""

    def test_usb_and_ble_wallpaper_lifecycle_and_full_error(self) -> None:
        img_a = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_YELLOW)
        img_b = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_RED)
        frame_a = encode_image_to_frame(img_a, dither="none", panel=PANEL_A1)
        frame_b = encode_image_to_frame(img_b, dither="none", panel=PANEL_A1)

        # ---- USB ----
        usb_mock = MockMoinkStream()
        usb_cli = MoinkUSBClient(stream=usb_mock)

        # Factory defaults: auto-switch OFF (0), rotation 30 min (1800)
        info0 = usb_cli.ping()
        self.assertEqual(info0["wp_cnt"], "0")
        self.assertEqual(info0["wp_act"], "0")
        self.assertEqual(info0["wp_idle"], "0")
        self.assertEqual(info0["wp_rot"], "1800")

        # Showing wallpaper on empty store raises helpful error
        with self.assertRaises(MoinkTransportError):
            usb_cli.show_wallpaper(0)

        # Upload 8 wallpapers; 1st silent, 2nd with --show
        r0 = usb_cli.save_wallpaper(frame_a, show=False)
        self.assertEqual(r0["slot"], "0")
        self.assertEqual(r0["wp_cnt"], "1")
        self.assertEqual(usb_mock.wp_act, 0)

        r1 = usb_cli.save_wallpaper(frame_b, show=True, wait_done=True)
        self.assertEqual(r1["slot"], "1")
        self.assertEqual(r1["wp_cnt"], "2")
        self.assertEqual(usb_mock.wp_act, 1)

        for i in range(2, 8):
            ri = usb_cli.save_wallpaper(frame_a, show=False)
            self.assertEqual(ri["slot"], str(i))

        # 9th wallpaper MUST fail with store_full prompting delete
        with self.assertRaises(MoinkTransportError) as ctx_full:
            usb_cli.save_wallpaper(frame_b, show=False)
        self.assertIn("已满", str(ctx_full.exception))

        # Configure idle=600 keeping default rotate=1800, then adjust rotate=900
        rc1 = usb_cli.configure_wallpaper(idle_s=600)
        self.assertEqual(rc1["wp_idle"], "600")
        self.assertEqual(rc1["wp_rot"], "1800")

        rc2 = usb_cli.configure_wallpaper(rotate_s=900)
        self.assertEqual(rc2["wp_idle"], "600")
        self.assertEqual(rc2["wp_rot"], "900")

        with self.assertRaises(ValueError):
            usb_cli.configure_wallpaper(idle_s=10)  # < 30s invalid

        # Show explicit slot & next slot, delete one, then clear all
        rs0 = usb_cli.show_wallpaper(0, wait_done=True)
        self.assertEqual(rs0["slot"], "0")
        rs_next = usb_cli.show_wallpaper(None)
        self.assertEqual(rs_next["slot"], "1")

        rd = usb_cli.delete_wallpaper(0)
        self.assertEqual(rd["wp_cnt"], "7")

        # After deleting 1 slot, uploading 1 more succeeds again
        r_again = usb_cli.save_wallpaper(frame_b)
        self.assertEqual(r_again["wp_cnt"], "8")

        rcl = usb_cli.clear_wallpapers()
        self.assertEqual(rcl["wp_cnt"], "0")
        self.assertEqual(usb_mock.wp_act, 0)

        # ---- BLE ----
        ble_mock = MockBLEBackend()
        with MoinkBLEClient(backend=ble_mock) as ble_cli:
            binfo = ble_cli.ping()
            self.assertEqual(binfo["wp_idle"], "0")
            self.assertEqual(binfo["wp_rot"], "1800")

            for i in range(8):
                rb = ble_cli.save_wallpaper(frame_a if i % 2 == 0 else frame_b, show=(i == 0))
                self.assertEqual(rb["slot"], str(i))
            with self.assertRaises(MoinkTransportError) as ctx_bfull:
                ble_cli.save_wallpaper(frame_a)
            self.assertIn("已满", str(ctx_bfull.exception))

            bc = ble_cli.configure_wallpaper(idle_s=900, rotate_s=1800)
            self.assertEqual(bc["wp_idle"], "900")
            self.assertEqual(bc["wp_rot"], "1800")

            bs = ble_cli.show_wallpaper(3)
            self.assertEqual(bs["slot"], "3")
            bd = ble_cli.delete_wallpaper(3)
            self.assertEqual(bd["wp_cnt"], "7")
            bcl = ble_cli.clear_wallpapers()
            self.assertEqual(bcl["wp_cnt"], "0")

    def test_keepalive_refreshes_timer_and_repaints_when_wallpaper_active(self) -> None:
        img = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_WHITE)
        mock_dev = MockMoinkStream()

        r1 = push_image_once(
            img,
            skip_unchanged=True,
            keepalive_if_skipped=True,
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.wp", stream=mock_dev),
        )
        self.assertEqual(r1["action"], "pushed")
        self.assertEqual(len(mock_dev.received_frames), 1)

        # Same image while dashboard active -> sends ONE keepalive PING, skips display
        ka_before = mock_dev.keepalive_count
        r2 = push_image_once(
            img,
            skip_unchanged=True,
            keepalive_if_skipped=True,
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.wp", stream=mock_dev),
        )
        self.assertEqual(r2["action"], "skipped")
        self.assertEqual(r2["reason"], "unchanged_keepalive")
        self.assertEqual(mock_dev.keepalive_count, ka_before + 1)
        self.assertEqual(len(mock_dev.received_frames), 1)

        # Device switched to wallpaper -> same image MUST repaint dashboard!
        mock_dev.wp_act = 1
        r3 = push_image_once(
            img,
            skip_unchanged=True,
            keepalive_if_skipped=True,
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.wp", stream=mock_dev),
        )
        self.assertEqual(r3["action"], "pushed")
        self.assertEqual(len(mock_dev.received_frames), 2)
        self.assertEqual(mock_dev.wp_act, 0)

    def test_cli_duration_parser(self) -> None:
        from moink_push.cli import _parse_duration_sec

        self.assertEqual(_parse_duration_sec("off", "--idle"), 0)
        self.assertEqual(_parse_duration_sec("0", "--idle"), 0)
        self.assertEqual(_parse_duration_sec("600", "--idle"), 600)
        self.assertEqual(_parse_duration_sec("10m", "--idle"), 600)
        self.assertEqual(_parse_duration_sec("30m", "--rotate"), 1800)
        self.assertEqual(_parse_duration_sec("2h", "--rotate"), 7200)
        self.assertEqual(_parse_duration_sec("1d", "--rotate"), 86400)
        with self.assertRaises(MoinkTransportError):
            _parse_duration_sec("15s", "--idle")
        with self.assertRaises(MoinkTransportError):
            _parse_duration_sec("abc", "--idle")


class TestArchitectureAndCliUX(unittest.TestCase):
    """Tests for BLE MTU chunking/validation, cross-channel cache, flock lock, wp backfill index, status & doctor."""

    def test_ble_notify_chunking_across_mtu_23_64_185_and_rejects_truncation(self) -> None:
        # 1. Valid chunked Notify works seamlessly even at minimum BLE ATT MTU=23, 64, and 185!
        for mtu in (23, 64, 185):
            backend = MockBLEBackend(mtu=mtu, device_id="A1B2")
            with MoinkBLEClient(backend=backend) as cli:
                full = cli.ping()
                self.assertEqual(full["id"], "A1B2")
                self.assertEqual(full["wp_rot"], "1800")

                ka = cli.ping(keepalive=True)
                self.assertEqual(ka["status"], "PONG")
                self.assertEqual(ka["id"], "A1B2")
                self.assertEqual(ka["wp_act"], "0")
                self.assertEqual(ka["disp_err"], "0")
                self.assertEqual(ka["live"], "0")
                if mtu == 23:
                    self.assertGreaterEqual(backend.last_notify_chunks, 3)

                # Long config OK (~64 B) also arrives completely intact at MTU 23 and 64
                cfg = cli.configure_wallpaper(idle_s=600, rotate_s=1800)
                self.assertEqual(cfg["wp_idle"], "600")
                self.assertEqual(cfg["wp_rot"], "1800")
                self.assertEqual(cfg["wp_cnt"], "0")

        # 2. Fault injection: if a broken peer truncates Notify at MTU=23 ("MOINK_USB PONG id=1A\n"),
        #    client MUST reject it instead of skipping repaint or polluting device_id!
        broken = MockBLEBackend(mtu=23, device_id="1A2B", label="ble:opaque-uuid", simulate_truncated_notify=True)
        with MoinkBLEClient(backend=broken) as cli:
            with self.assertRaises(MoinkTransportError):
                cli.ping(keepalive=True)
            self.assertIsNone(cli.device_id)

    def test_slot_bounds_reject_wraparound_256_and_negative(self) -> None:
        from moink_push import cli as cli_mod

        usb_mock = MockMoinkStream(device_id="S001")
        cli = MoinkUSBClient(stream=usb_mock)
        frame = encode_image_to_frame(Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_WHITE))
        cli.save_wallpaper(frame)
        self.assertEqual(len(usb_mock.wallpapers), 1)

        # Client level MUST reject out-of-range slots before touching wire
        for bad_slot in (-1, 8, 255, 256):
            with self.assertRaises(ValueError):
                cli.delete_wallpaper(bad_slot)
            with self.assertRaises(ValueError):
                cli.show_wallpaper(bad_slot)
        self.assertEqual(len(usb_mock.wallpapers), 1)  # slot 0 untouched!

        # CLI level MUST reject `wp rm 256` and `wp show 256`
        ap = cli_mod.build_parser()
        for bad_argv in (["wp", "rm", "256"], ["wp", "rm", "-1"], ["wp", "show", "256"]):
            with self.assertRaises(SystemExit) as ctx:
                ap.parse_args(bad_argv)
            self.assertEqual(ctx.exception.code, 2)

    def test_legacy_desk_firmware_rejected_before_clobbering_screen(self) -> None:
        legacy_usb = MockMoinkStream(legacy_no_wallpaper=True)
        frame = encode_image_to_frame(Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_RED))
        cli = MoinkUSBClient(stream=legacy_usb)
        with self.assertRaises(MoinkTransportError) as ctx:
            cli.save_wallpaper(frame, show=False)
        self.assertIn("不支持空闲壁纸", str(ctx.exception))
        self.assertEqual(len(legacy_usb.received_frames), 0)
        self.assertEqual(len(legacy_usb.wallpapers), 0)

    def test_batch_preview_refuses_to_overwrite_source_images(self) -> None:
        from moink_push import cli as cli_mod

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            p1 = td_path / "demo.png"
            p2 = td_path / "demo_eink.png"
            Image.new("RGB", (120, 160), RGB_YELLOW).save(p1)
            Image.new("RGB", (120, 160), RGB_RED).save(p2)
            orig_bytes = p2.read_bytes()

            rc = cli_mod.main(
                ["wp", "add", str(p1), str(p2), "--save-preview", str(td_path), "--dry-run"]
            )
            self.assertEqual(rc, 1)
            self.assertEqual(p2.read_bytes(), orig_bytes, "Source demo_eink.png must NOT be overwritten!")

    def test_cross_channel_usb_ble_tag_dedup_port_swap_and_ble_addr(self) -> None:
        img = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_RED)
        board_a_usb = MockMoinkStream(device_id="AAAA")
        board_b_usb = MockMoinkStream(device_id="BBBB")
        board_a_ble = MockBLEBackend(device_id="AAAA")
        board_a_ble_addr = MockBLEBackend(device_id="AAAA", label="ble:11223344-UUID-ADDR")

        # 1. Push over USB to Board A on /dev/cu.shared
        r_a = push_image_once(
            img,
            skip_unchanged=True,
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.shared", stream=board_a_usb),
        )
        self.assertEqual(r_a["action"], "pushed")
        self.assertEqual(r_a["device"], "dev:AAAA")

        # 2. Swap to Board B on the SAME /dev/cu.shared USB port -> MUST NOT skip!
        r_b = push_image_once(
            img,
            skip_unchanged=True,
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.shared", stream=board_b_usb),
        )
        self.assertEqual(r_b["action"], "pushed")
        self.assertEqual(r_b["device"], "dev:BBBB")
        self.assertEqual(len(board_b_usb.received_frames), 1)

        # 3. Same physical Board A (already painted live_shown=1 with matching live_tag) over BLE (MoInk-AAAA)
        #    -> verifies true chip ID via INFO, matches device tag, and skips!
        board_a_ble.live_shown = 1
        board_a_ble.live_tag = board_a_usb.live_tag
        r_ble = push_image_once(
            img,
            skip_unchanged=True,
            client_factory=lambda: MoinkBLEClient(backend=board_a_ble),
        )
        self.assertEqual(r_ble["action"], "skipped")
        self.assertEqual(len(board_a_ble.received_frames), 0)

        # 4. Same physical Board A over opaque --ble-addr UUID -> sees live=1 & matching tag, skips!
        board_a_ble_addr.live_shown = 1
        board_a_ble_addr.live_tag = board_a_usb.live_tag
        r_addr = push_image_once(
            img,
            skip_unchanged=True,
            client_factory=lambda: MoinkBLEClient(backend=board_a_ble_addr),
        )
        self.assertEqual(r_addr["action"], "skipped")
        self.assertEqual(r_addr["device"], "dev:AAAA")
        self.assertEqual(len(board_a_ble_addr.received_frames), 0)

        # 5. Clearing device A clears live_tag -> next BLE push repaints Board A!
        board_a_ble.core_handle_clear(2)
        r_ble2 = push_image_once(
            img,
            skip_unchanged=True,
            client_factory=lambda: MoinkBLEClient(backend=board_a_ble),
        )
        self.assertEqual(r_ble2["action"], "pushed")
        self.assertEqual(len(board_a_ble.received_frames), 1)

    def test_keepalive_repaints_on_disp_err_and_reboot(self) -> None:
        img = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_WHITE)
        dev = MockMoinkStream(device_id="KA01")

        r1 = push_image_once(
            img,
            skip_unchanged=True,
            keepalive_if_skipped=True,
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.ka", stream=dev),
        )
        self.assertEqual(r1["action"], "pushed")
        self.assertEqual(dev.live_shown, 1)

        # Simulate failed display on previous push -> keepalive MUST repaint!
        dev.disp_err = -2
        r2 = push_image_once(
            img,
            skip_unchanged=True,
            keepalive_if_skipped=True,
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.ka", stream=dev),
        )
        self.assertEqual(r2["action"], "pushed")
        self.assertEqual(len(dev.received_frames), 2)

        # Reset error, simulate device reboot (live_shown=0) -> keepalive MUST repaint!
        dev.disp_err = 0
        dev.core_handle_reboot()
        self.assertEqual(dev.live_shown, 0)
        r3 = push_image_once(
            img,
            skip_unchanged=True,
            keepalive_if_skipped=True,
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.ka", stream=dev),
        )
        self.assertEqual(r3["action"], "pushed")
        self.assertEqual(len(dev.received_frames), 3)

    def test_push_instance_lock_blocks_overlap(self) -> None:
        from moink_push.daemon import push_instance_lock

        with tempfile.TemporaryDirectory() as td:
            lf = Path(td) / "push.lock"
            with push_instance_lock(lf):
                with self.assertRaises(MoinkBusyError):
                    with push_instance_lock(lf):
                        pass
            with push_instance_lock(lf):
                pass

    def test_cli_status_wp_backfill_index_show_wait_failure_and_lock(self) -> None:
        import io
        from contextlib import redirect_stdout
        from moink_push import cli as cli_mod
        from moink_push import wallpaper_index as wpi
        from moink_push.daemon import push_instance_lock

        usb_mock = MockMoinkStream(panel=1, preset=2, device_id="CAFE")

        def make_cli(_args):
            return MoinkUSBClient(port="/dev/cu.cafe", stream=usb_mock)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            img_paths = []
            for i in range(9):
                p = td_path / f"wp{i}.png"
                Image.new("RGB", (120, 160), PALETTE_RGB[i % 4]).save(p)
                img_paths.append(p)
            idx_file = td_path / "wallpapers.json"
            lock_file = td_path / "push.lock"

            def run_cli(argv):
                buf = io.StringIO()
                with mock.patch.object(cli_mod, "_open_client", side_effect=make_cli), mock.patch.object(
                    cli_mod, "DEFAULT_LOCK_FILE", lock_file
                ), mock.patch.object(
                    wpi, "DEFAULT_WP_INDEX_FILE", idx_file
                ), mock.patch.object(
                    cli_mod, "get_wallpaper_index_record",
                    side_effect=lambda k: wpi.get_wallpaper_index_record(k, index_file=idx_file),
                ), mock.patch.object(
                    cli_mod, "reconcile_wallpaper_entries",
                    side_effect=lambda k, c: wpi.reconcile_wallpaper_entries(k, c, index_file=idx_file),
                ), mock.patch.object(
                    cli_mod, "record_wallpaper_add",
                    side_effect=lambda k, s, **kw: wpi.record_wallpaper_add(k, s, index_file=idx_file, **kw),
                ), mock.patch.object(
                    cli_mod, "record_wallpaper_delete",
                    side_effect=lambda k, s, **kw: wpi.record_wallpaper_delete(k, s, index_file=idx_file, **kw),
                ), mock.patch.object(
                    cli_mod, "record_wallpaper_clear",
                    side_effect=lambda k, **kw: wpi.record_wallpaper_clear(k, index_file=idx_file, **kw),
                ), redirect_stdout(buf):
                    rc = cli_mod.main(argv)
                return rc, buf.getvalue()

            # 1. status human & json
            rc, out_h = run_cli(["status"])
            self.assertEqual(rc, 0)
            self.assertIn("整合板 (preset=2)", out_h)
            self.assertIn("CAFE", out_h)
            self.assertIn("4.12 V", out_h)

            rc, out_j = run_cli(["status", "--json"])
            self.assertEqual(rc, 0)
            st_doc = json.loads(out_j)
            self.assertEqual(st_doc["device_id"], "CAFE")
            self.assertEqual(st_doc["info"]["panel"], "A1")

            # 2. Fill all 8 slots (0..7), delete slot 0, then add wp8.png -> physical hole 0 backfill!
            #    Firmware places wp8 at logical slot 0 -> [wp8, wp1, wp2, wp3, wp4, wp5, wp6, wp7].
            rc, _ = run_cli(["wp", "add", *[str(p) for p in img_paths[:8]]])
            self.assertEqual(rc, 0)
            rc, _ = run_cli(["wp", "rm", "0"])
            self.assertEqual(rc, 0)
            rc, _ = run_cli(["wp", "add", str(img_paths[8])])
            self.assertEqual(rc, 0)

            rc, out_ls_j = run_cli(["wp", "ls", "--json"])
            self.assertEqual(rc, 0)
            ls_doc = json.loads(out_ls_j)
            self.assertTrue(ls_doc["index_synced"])
            self.assertEqual(
                [s["name"] for s in ls_doc["slots"]],
                ["wp8.png", "wp1.png", "wp2.png", "wp3.png", "wp4.png", "wp5.png", "wp6.png", "wp7.png"],
            )

            # 3. Showing slot 1 (wp1) then deleting slot 0 (wp8) shifts active display marker to slot 0 (wp1)!
            rc, _ = run_cli(["wp", "show", "1"])
            self.assertEqual(rc, 0)
            rc, _ = run_cli(["wp", "rm", "0"])
            self.assertEqual(rc, 0)
            rc, out_ls_shift = run_cli(["wp", "ls", "--json"])
            ls_shift = json.loads(out_ls_shift)
            self.assertTrue(ls_shift["slots"][0]["active"])
            self.assertEqual(ls_shift["slots"][0]["name"], "wp1.png")

            # 4. wp add respects flock lock while another push holds it
            with push_instance_lock(lock_file):
                rc, _ = run_cli(["wp", "clear"])
                self.assertEqual(rc, 1)

            # 5. wp on / off & clear
            rc, out_on = run_cli(["wp", "on", "15m"])
            self.assertEqual(rc, 0)
            self.assertEqual(usb_mock.wp_idle, 900)
            self.assertIn("15 分钟", out_on)

            rc, _ = run_cli(["wp", "off"])
            self.assertEqual(rc, 0)
            self.assertEqual(usb_mock.wp_idle, 0)

            rc, _ = run_cli(["wp", "clear"])
            self.assertEqual(rc, 0)

            # 6. wp add --show --wait when display fails (disp_err=-1):
            #    slot IS saved and local index MUST still record it before reporting display error!
            usb_mock.disp_err = -1
            rc, _ = run_cli(["wp", "add", str(img_paths[0]), "--show", "--wait"])
            self.assertEqual(rc, 1)
            self.assertEqual(len(usb_mock.wallpapers), 1)
            usb_mock.disp_err = 0
            rc, out_after_err = run_cli(["wp", "ls", "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual([s["name"] for s in json.loads(out_after_err)["slots"]], ["wp0.png"])

            # 7. External out-of-sync store modification hides unreliable filenames
            usb_mock.core_handle_wallpaper(3, 0)  # clear on device behind CLI's back
            frame0 = encode_image_to_frame(Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_WHITE))
            usb_mock.core_finish_frame(frame0[:FRAME_HDR_LEN], frame0[FRAME_HDR_LEN:], save_wp=True, show_wp=False, expect_crc=parse_frame_header(frame0[:FRAME_HDR_LEN])["crc"])
            usb_mock.core_finish_frame(frame0[:FRAME_HDR_LEN], frame0[FRAME_HDR_LEN:], save_wp=True, show_wp=False, expect_crc=parse_frame_header(frame0[:FRAME_HDR_LEN])["crc"])
            rc, out_unsync = run_cli(["wp", "ls", "--json"])
            unsync_doc = json.loads(out_unsync)
            self.assertFalse(unsync_doc["index_synced"])
            self.assertTrue(all("未知" in s["name"] for s in unsync_doc["slots"]))

    def test_doctor_no_ble_conflict_and_launchctl_error_handling(self) -> None:
        import plistlib
        from moink_push.daemon import uninstall_launch_agent
        from moink_push.doctor import check_device_handshake, check_launch_agent, run_doctor

        # 1. Healthy & misconfigured device checks
        good = MockMoinkStream(panel=1, preset=2, disp_err=0, device_id="D001")
        checks_ok = check_device_handshake(
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.good", stream=good)
        )
        self.assertTrue(all(c.status == "ok" for c in checks_ok), checks_ok)

        bad = MockMoinkStream(panel=0, preset=0, disp_err=-3, device_id="D002")
        bad.wp_idle = 600
        checks_bad = check_device_handshake(
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.bad", stream=bad)
        )
        by_name = {c.name: c for c in checks_bad}
        self.assertEqual(by_name["硬件配置"].status, "warn")
        self.assertEqual(by_name["屏幕与供电"].status, "fail")
        self.assertEqual(by_name["空闲壁纸"].status, "warn")

        # 2. doctor --no-ble MUST NOT fall back to BLE client when no USB exists
        with mock.patch("moink_push.doctor.list_usb_ports", return_value=[]), mock.patch(
            "moink_push.transport.list_usb_ports", return_value=[]
        ), mock.patch(
            "moink_push.ble_transport.MoinkBLEClient",
            side_effect=AssertionError("MoinkBLEClient must not be constructed with --no-ble!"),
        ):
            checks_noble = run_doctor(scan_ble=False, via="auto")
            self.assertTrue(any(c.name == "设备握手" for c in checks_noble))

        # Explicit --no-ble + --via ble conflict raises
        with self.assertRaises(MoinkTransportError):
            run_doctor(scan_ble=False, via="ble")

        # 3. launchctl print timeout -> doctor reports warn (NOT "运行中")
        with tempfile.TemporaryDirectory() as td:
            pf = Path(td) / "com.moink.usbpush.plist"
            with pf.open("wb") as f:
                plistlib.dump({"Label": "com.moink.usbpush", "StartInterval": 120, "ProgramArguments": []}, f)
            with mock.patch("moink_push.doctor.subprocess.run", side_effect=subprocess.TimeoutExpired("launchctl", 3)):
                c_timeout = check_launch_agent(plist_file=pf, log_dir=Path(td))
            self.assertEqual(c_timeout.status, "warn")
            self.assertIn("无法确认", c_timeout.summary)

            # 4. uninstall_launch_agent surfaces real bootout error and preserves plist
            bad_res = subprocess.CompletedProcess(["launchctl"], 1, stdout="", stderr="Operation not permitted")
            with mock.patch("moink_push.daemon.launch_agent_path", return_value=pf), mock.patch(
                "moink_push.daemon.subprocess.run", return_value=bad_res
            ):
                with self.assertRaises(MoinkTransportError):
                    uninstall_launch_agent()
            self.assertTrue(pf.exists(), "plist must be preserved when bootout fails!")


class TestRound2ReviewRegressions(unittest.TestCase):
    """Targeted regression tests for every P1 & P2 finding from Codex round-2 recheck."""

    def test_macos_case_insensitive_and_hardlink_preview_collisions(self) -> None:
        import os
        from moink_push import cli as cli_mod

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            p1 = td_path / "demo.png"
            p2 = td_path / "DEMO_EINK.PNG"
            Image.new("RGB", (100, 140), RGB_YELLOW).save(p1)
            Image.new("RGB", (100, 140), RGB_RED).save(p2)
            orig2 = p2.read_bytes()

            rc = cli_mod.main(
                ["wp", "add", str(p1), str(p2), "--save-preview", str(td_path), "--dry-run"]
            )
            self.assertEqual(rc, 1)
            self.assertEqual(p2.read_bytes(), orig2, "DEMO_EINK.PNG must NOT be overwritten!")

            # Hard-link collision test
            hl_dir = td_path / "hl"
            hl_dir.mkdir()
            src = hl_dir / "photo.png"
            hl = hl_dir / "photo_eink.png"
            Image.new("RGB", (100, 140), RGB_BLACK).save(src)
            os.link(src, hl)
            orig_src = src.read_bytes()

            rc_hl = cli_mod.main(
                ["wp", "add", str(src), "--save-preview", str(hl), "--dry-run"]
            )
            self.assertEqual(rc_hl, 1)
            self.assertEqual(src.read_bytes(), orig_src)

    def test_unsynced_index_persists_across_equal_count_replacement(self) -> None:
        from moink_push import wallpaper_index as wpi

        with tempfile.TemporaryDirectory() as td:
            idx = Path(td) / "wp.json"
            wpi.record_wallpaper_add("dev:EQ01", 0, wp_cnt=1, expected_prev_cnt=0, source_path="/tmp/A.png", index_file=idx)
            wpi.record_wallpaper_add("dev:EQ01", 1, wp_cnt=2, expected_prev_cnt=1, source_path="/tmp/B.png", index_file=idx)

            # Peer deletes A -> count becomes 1 -> reconcile persists synced=False, entries=[]
            entries1, synced1, ok1 = wpi.reconcile_wallpaper_entries("dev:EQ01", 1, index_file=idx)
            self.assertFalse(synced1)
            self.assertTrue(ok1)
            self.assertEqual(entries1, [])

            # Peer adds X -> count returns to 2 -> MUST NOT resurrect stale [A, B]!
            entries2, synced2, ok2 = wpi.reconcile_wallpaper_entries("dev:EQ01", 2, index_file=idx)
            self.assertFalse(synced2)
            self.assertTrue(ok2)
            self.assertEqual(entries2, [])

    def test_legacy_guard_cannot_be_bypassed_via_push_frame_or_reopen_or_bad_reply(self) -> None:
        from moink_push.base_client import BaseMoinkClient

        frame = encode_image_to_frame(Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_RED))

        # 1. Direct push_frame(..., save_wallpaper=True) on legacy USB & BLE mocks
        leg_usb = MockMoinkStream(legacy_no_wallpaper=True)
        with self.assertRaises(MoinkTransportError):
            MoinkUSBClient(stream=leg_usb).push_frame(frame, save_wallpaper=True)
        self.assertEqual(len(leg_usb.received_frames), 0)

        leg_ble = MockBLEBackend(legacy_no_wallpaper=True)
        with MoinkBLEClient(backend=leg_ble) as bcli:
            with self.assertRaises(MoinkTransportError):
                bcli.push_frame(frame, save_wallpaper=True)
        self.assertEqual(len(leg_ble.received_frames), 0)

        # 2. Reused BLE client closed after modern peer, then reconnected to legacy peer
        mod_ble = MockBLEBackend(device_id="MOD1")
        reused = MoinkBLEClient(backend=mod_ble)
        with reused:
            reused.save_wallpaper(frame)
            self.assertTrue(reused._wp_supported)
        self.assertIsNone(reused._wp_supported)
        self.assertIsNone(reused._device_id)

        reused._backend = leg_ble
        with reused:
            with self.assertRaises(MoinkTransportError):
                reused.save_wallpaper(frame)
        self.assertEqual(len(leg_ble.received_frames), 0)

        # 3. Invalid slot/wp_cnt/show reply values rejected
        with self.assertRaises(MoinkTransportError):
            BaseMoinkClient._validate_wallpaper_save_reply(
                {"status": "OK", "slot": "9", "wp_cnt": "1", "show": "0", "raw": "bad"},
                expected_show=True,
            )
        with self.assertRaises(MoinkTransportError):
            BaseMoinkClient._validate_wallpaper_save_reply(
                {"status": "OK", "slot": "0", "wp_cnt": "1", "show": "1", "raw": "bad"},
                expected_show=False,
            )

    def test_keepalive_mtu53_missing_live_rejected(self) -> None:
        # At MTU=53 (50 B single notify ceiling), `live=0` is truncated away after `wp_act=0`
        broken = MockBLEBackend(
            mtu=53, device_id="1A2B", simulate_truncated_notify=True
        )
        with MoinkBLEClient(backend=broken) as cli:
            with self.assertRaises(MoinkTransportError):
                cli.ping(keepalive=True)

    def test_explicit_ble_addr_connects_to_target_device_without_skipping(self) -> None:
        img = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_YELLOW)
        board_a = MockBLEBackend(device_id="AAAA")
        board_b = MockBLEBackend(device_id="BBBB", label="ble:UUID-B")

        push_image_once(
            img,
            skip_unchanged=True,
            client_factory=lambda: MoinkBLEClient(backend=board_a),
        )
        created = []

        def fake_create(**kwargs):
            created.append(kwargs)
            return MoinkBLEClient(backend=board_b)

        with mock.patch("moink_push.daemon.create_moink_client", side_effect=fake_create):
            res = push_image_once(
                img,
                via="ble",
                ble_addr="UUID-B",
                skip_unchanged=True,
            )
        self.assertEqual(len(created), 1, "Must connect to UUID-B instead of pre-skipping via Board A!")
        self.assertEqual(res["action"], "pushed")
        self.assertEqual(res["device"], "dev:BBBB")
        self.assertEqual(len(board_b.received_frames), 1)

    def test_next_wallpaper_uses_shown_slot_not_store_cursor(self) -> None:
        usb_mock = MockMoinkStream(device_id="NXT1")
        cli = MoinkUSBClient(stream=usb_mock)
        fa = encode_image_to_frame(Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_YELLOW))
        fb = encode_image_to_frame(Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_RED))

        cli.save_wallpaper(fa, show=True)    # slot 0 shown -> shown_slot=0
        cli.save_wallpaper(fb, show=False)   # slot 1 silently saved -> store_cur=1, shown_slot STILL 0
        st = cli.ping()
        self.assertEqual(st["wp_act"], "1")
        self.assertEqual(st["wp_cur"], "0")

        # "Next" (slot=None) MUST advance to slot 1 (B), NOT repeat slot 0 (A)!
        rep = cli.show_wallpaper(None)
        self.assertEqual(rep["slot"], "1")

    def test_doctor_skips_handshake_when_flock_held(self) -> None:
        from moink_push.daemon import push_instance_lock
        from moink_push.doctor import check_device_handshake

        with tempfile.TemporaryDirectory() as td:
            lf = Path(td) / "busy.lock"
            with push_instance_lock(lf):
                with mock.patch(
                    "moink_push.doctor.create_moink_client",
                    side_effect=AssertionError("Must not probe/open device while flock is held!"),
                ):
                    checks = check_device_handshake(lock_file=lf)
            self.assertEqual(len(checks), 1)
            self.assertEqual(checks[0].status, "warn")
            self.assertIn("已跳过握手", checks[0].summary)

    def test_index_write_failure_is_reported_honestly_on_show_wait_error(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from moink_push import cli as cli_mod
        from moink_push import wallpaper_index as wpi

        usb_mock = MockMoinkStream(device_id="IDXF", disp_err=-1)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            p1 = td_path / "a.png"
            Image.new("RGB", (100, 140), RGB_WHITE).save(p1)
            bad_idx_dir = td_path / "idx_is_dir"
            bad_idx_dir.mkdir()
            lf = td_path / "push.lock"

            out_buf, err_buf = io.StringIO(), io.StringIO()
            with mock.patch.object(
                cli_mod, "_open_client", side_effect=lambda _a: MoinkUSBClient(port="/dev/cu.x", stream=usb_mock)
            ), mock.patch.object(cli_mod, "DEFAULT_LOCK_FILE", lf), mock.patch.object(
                cli_mod,
                "record_wallpaper_add",
                side_effect=lambda k, s, **kw: wpi.record_wallpaper_add(k, s, index_file=bad_idx_dir, **kw),
            ), redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = cli_mod.main(["wp", "add", str(p1), "--show", "--wait"])

            self.assertEqual(rc, 1)
            self.assertIn("本地索引写入失败", err_buf.getvalue())
            self.assertNotIn("本地索引已更新", err_buf.getvalue())

    def test_install_agent_bootout_error_and_doctor_print_perm_error(self) -> None:
        import plistlib
        from moink_push.daemon import install_launch_agent
        from moink_push.doctor import check_launch_agent

        with tempfile.TemporaryDirectory() as td:
            pf = Path(td) / "com.moink.usbpush.plist"
            orig_bytes = plistlib.dumps({"Label": "com.moink.usbpush", "StartInterval": 99, "ProgramArguments": []})
            pf.write_bytes(orig_bytes)

            perm_err = subprocess.CompletedProcess(["launchctl"], 1, stdout="", stderr="Operation not permitted")
            with mock.patch("moink_push.daemon.launch_agent_path", return_value=pf), mock.patch(
                "moink_push.daemon.subprocess.run", return_value=perm_err
            ):
                with self.assertRaises(MoinkTransportError):
                    install_launch_agent(interval_s=120)
            self.assertEqual(pf.read_bytes(), orig_bytes, "Existing plist must NOT be overwritten when bootout fails!")

            with mock.patch("moink_push.doctor.subprocess.run", return_value=perm_err):
                chk = check_launch_agent(plist_file=pf, log_dir=Path(td))
            self.assertEqual(chk.status, "warn")
            self.assertIn("无法确认", chk.summary)
            self.assertIn("Operation not permitted", chk.summary)


class TestHardeningAndCleanupRegressions(unittest.TestCase):
    """Focused regression tests for real transport, index, BLE timeout, cache, and CLI bugs."""

    def test_wp_ls_warns_on_index_persist_failure_and_wp_status_is_pure_readonly(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from moink_push import cli as cli_mod
        from moink_push import wallpaper_index as wpi

        with tempfile.TemporaryDirectory() as td:
            idx = Path(td) / "wp.json"
            lf = Path(td) / "push.lock"

            usb_mock = MockMoinkStream(device_id="G002")
            frame = encode_image_to_frame(Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_WHITE))
            MoinkUSBClient(stream=usb_mock).save_wallpaper(frame)  # count=1
            wpi.record_wallpaper_add("dev:G002", 0, wp_cnt=1, expected_prev_cnt=0, source_path="/tmp/A.png", index_file=idx)
            wpi.record_wallpaper_add("dev:G002", 1, wp_cnt=2, expected_prev_cnt=1, source_path="/tmp/B.png", index_file=idx)

            # 1. If os.replace fails during wp ls invalidation, read-only wp ls warns on stderr and still exits 0
            out_b, err_b = io.StringIO(), io.StringIO()
            with mock.patch.object(cli_mod, "_open_client", side_effect=lambda _a: MoinkUSBClient(port="/dev/cu.g2", stream=usb_mock)), mock.patch.object(
                cli_mod, "DEFAULT_LOCK_FILE", lf
            ), mock.patch.object(
                cli_mod, "reconcile_wallpaper_entries",
                side_effect=lambda k, c: wpi.reconcile_wallpaper_entries(k, c, index_file=idx),
            ), mock.patch("moink_push.wallpaper_index.os.replace", side_effect=OSError("disk full")), redirect_stdout(out_b), redirect_stderr(err_b):
                rc = cli_mod.main(["wp", "ls"])
            self.assertEqual(rc, 0)
            self.assertIn("写盘失败", err_b.getvalue())

            # 2. wp status is purely read-only (never touches local wallpaper index)
            out_s = io.StringIO()
            with mock.patch.object(cli_mod, "_open_client", side_effect=lambda _a: MoinkUSBClient(port="/dev/cu.g2", stream=usb_mock)), mock.patch.object(
                cli_mod, "DEFAULT_LOCK_FILE", lf
            ), mock.patch.object(
                cli_mod, "reconcile_wallpaper_entries",
                side_effect=AssertionError("wp status must not write local index"),
            ), redirect_stdout(out_s):
                rc_st = cli_mod.main(["wp", "status", "--json"])
            self.assertEqual(rc_st, 0)
            self.assertEqual(json.loads(out_s.getvalue())["wp_cnt"], 1)

    def test_legacy_firmware_missing_wp_cnt_does_not_wipe_local_index(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from moink_push import cli as cli_mod
        from moink_push import wallpaper_index as wpi

        leg_ble = MockBLEBackend(device_id="OLD1", label="ble:MoInk-OLD1", legacy_no_wallpaper=True)
        with tempfile.TemporaryDirectory() as td:
            idx = Path(td) / "wp.json"
            lf = Path(td) / "push.lock"
            wpi.record_wallpaper_add("ble:MoInk-OLD1", 0, wp_cnt=1, expected_prev_cnt=0, source_path="/tmp/keep.png", index_file=idx)

            out_b, err_b = io.StringIO(), io.StringIO()
            with mock.patch.object(cli_mod, "_open_client", side_effect=lambda _a: MoinkBLEClient(backend=leg_ble)), mock.patch.object(
                cli_mod, "DEFAULT_LOCK_FILE", lf
            ), mock.patch.object(
                cli_mod, "reconcile_wallpaper_entries",
                side_effect=lambda k, c: wpi.reconcile_wallpaper_entries(k, c, index_file=idx),
            ), redirect_stdout(out_b), redirect_stderr(err_b):
                rc = cli_mod.main(["wp", "ls", "--json"])
            self.assertEqual(rc, 1)
            self.assertIn("不支持空闲壁纸", err_b.getvalue())
            self.assertEqual(len(wpi.load_wallpaper_entries("ble:MoInk-OLD1", index_file=idx)), 1)

    def test_ble_addr_and_name_conflict_rejected_and_info_id_overrides_spoofed_label(self) -> None:
        with self.assertRaises(MoinkTransportError):
            create_moink_client(ble_addr="UUID-B", ble_name="MoInk-AAAA")
        with self.assertRaises(ValueError):
            MoinkBLEClient(address="UUID-B", name="MoInk-AAAA")

        img = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_RED)
        board_a = MockBLEBackend(device_id="AAAA")
        board_b_spoofed_label = MockBLEBackend(device_id="BBBB", label="ble:MoInk-AAAA")
        board_b_spoofed_label.live_shown = 1

        push_image_once(
            img,
            skip_unchanged=True,
            client_factory=lambda: MoinkBLEClient(backend=board_a),
        )
        res = push_image_once(
            img,
            skip_unchanged=True,
            client_factory=lambda: MoinkBLEClient(backend=board_b_spoofed_label),
        )
        self.assertEqual(res["action"], "pushed")
        self.assertEqual(res["device"], "dev:BBBB")
        self.assertEqual(len(board_b_spoofed_label.received_frames), 1)

    def test_authoritative_device_tag_dedup_and_legacy_tagless_always_repaints(self) -> None:
        img_a = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_YELLOW)
        img_b = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_RED)
        dev = MockMoinkStream(device_id="CCH1")

        # 1. Push A -> pushed, device live_tag = tag(A)
        ra = push_image_once(
            img_a, skip_unchanged=True, keepalive_if_skipped=True,
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.c", stream=dev),
        )
        self.assertEqual(ra["action"], "pushed")

        # 2. Push B -> tag differs -> pushed, device live_tag = tag(B)
        rb = push_image_once(
            img_b, skip_unchanged=True, keepalive_if_skipped=True,
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.c", stream=dev),
        )
        self.assertEqual(rb["action"], "pushed")

        # 3. Push A again -> device reports tag(B) != tag(A) -> repaints A!
        ra2 = push_image_once(
            img_a, skip_unchanged=True, keepalive_if_skipped=True,
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.c", stream=dev),
        )
        self.assertEqual(ra2["action"], "pushed")
        self.assertEqual(len(dev.received_frames), 3)

        # 4. Legacy tagless device -> never falsely skips
        leg = MockMoinkStream(device_id="LEG9", legacy_no_wallpaper=True)
        push_image_once(
            img_a, skip_unchanged=True,
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.l", stream=leg),
        )
        r_leg2 = push_image_once(
            img_a, skip_unchanged=True,
            client_factory=lambda: MoinkUSBClient(port="/dev/cu.l", stream=leg),
        )
        self.assertEqual(r_leg2["action"], "pushed")
        self.assertEqual(len(leg.received_frames), 2)

    def test_setup_cli_distinguishes_pending_ble_unpair_from_completed_usb_unpair(self) -> None:
        from moink_push import cli as cli_mod
        import io
        from contextlib import redirect_stdout

        class _FakePendingClient:
            port = "ble:MoInk-P123"
            device_id = "P123"
            def __enter__(self): return self
            def __exit__(self, *a): return None
            def ble_unpair(self):
                return {"status": "OK", "ble_sec": "just_works", "bonded": "1", "pending": "1",
                        "raw": "MOINK_USB OK ble_sec=just_works bonded=1 pending=1"}
            def set_ble_pin(self, pin):
                return {"status": "OK", "ble_sec": "pin", "bonded": "1", "pending": "1",
                        "raw": "MOINK_USB OK ble_sec=pin bonded=1 pending=1"}

        with tempfile.TemporaryDirectory() as td:
            lk = Path(td) / "push.lock"
            out = io.StringIO()
            with mock.patch.object(cli_mod, "DEFAULT_LOCK_FILE", lk), mock.patch.object(
                cli_mod, "_open_client", return_value=_FakePendingClient()
            ), redirect_stdout(out):
                rc = cli_mod.main(["setup", "--ble-unpair"])
            self.assertEqual(rc, 0)
            self.assertIn("已受理", out.getvalue())

            out2 = io.StringIO()
            with mock.patch.object(cli_mod, "DEFAULT_LOCK_FILE", lk), mock.patch.object(
                cli_mod, "_open_client", return_value=_FakePendingClient()
            ), redirect_stdout(out2):
                rc2 = cli_mod.main(["setup", "--ble-pin", "123456"])
            self.assertEqual(rc2, 0)
            self.assertIn("已受理", out2.getvalue())

    def test_launchctl_112_domain_error_not_treated_as_unloaded(self) -> None:
        import plistlib
        from moink_push.daemon import install_launch_agent, uninstall_launch_agent
        from moink_push.doctor import check_launch_agent

        domain_112 = subprocess.CompletedProcess(
            ["launchctl"], 112, stdout="", stderr="Could not find domain for"
        )

        with tempfile.TemporaryDirectory() as td:
            pf = Path(td) / "com.moink.usbpush.plist"
            orig_bytes = plistlib.dumps({"Label": "com.moink.usbpush", "StartInterval": 77, "ProgramArguments": []})
            pf.write_bytes(orig_bytes)

            with mock.patch("moink_push.doctor.subprocess.run", return_value=domain_112):
                chk = check_launch_agent(plist_file=pf, log_dir=Path(td))
            self.assertEqual(chk.status, "warn")
            self.assertIn("无法确认", chk.summary)
            self.assertIn("Could not find domain", chk.summary)

            with mock.patch("moink_push.daemon.launch_agent_path", return_value=pf), mock.patch(
                "moink_push.daemon.subprocess.run", return_value=domain_112
            ):
                with self.assertRaises(MoinkTransportError):
                    uninstall_launch_agent()
            self.assertTrue(pf.exists())

            with mock.patch("moink_push.daemon.launch_agent_path", return_value=pf), mock.patch(
                "moink_push.daemon.subprocess.run", return_value=domain_112
            ):
                with self.assertRaises(MoinkTransportError):
                    install_launch_agent(interval_s=300)
            self.assertEqual(pf.read_bytes(), orig_bytes)

    def test_malformed_wp_status_fields_rejected_before_modifying_index(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from moink_push import cli as cli_mod
        from moink_push import wallpaper_index as wpi

        class _MalformedClient:
            def __init__(self, info):
                self._info = info
                self.port = "/dev/cu.bad"
                self.device_id = "BAD1"
            def __enter__(self): return self
            def __exit__(self, *a): return None
            def ping(self, **kw): return dict(self._info)

        bad_cases = [
            {"status": "PONG", "id": "BAD1", "wp_cnt": "0", "wp_cur": "0", "wp_act": "0", "wp_idle": "bad", "wp_rot": "1800", "raw": "bad1"},
            {"status": "PONG", "id": "BAD1", "wp_cnt": "9", "wp_cur": "0", "wp_act": "0", "wp_idle": "0", "wp_rot": "1800", "raw": "bad2"},
            {"status": "PONG", "id": "BAD1", "wp_cnt": "2", "wp_cur": "5", "wp_act": "0", "wp_idle": "0", "wp_rot": "1800", "raw": "bad3"},
        ]

        with tempfile.TemporaryDirectory() as td:
            idx = Path(td) / "wp.json"
            lf = Path(td) / "push.lock"
            wpi.record_wallpaper_add("dev:BAD1", 0, wp_cnt=1, expected_prev_cnt=0, source_path="/tmp/keep1.png", index_file=idx)
            wpi.record_wallpaper_add("dev:BAD1", 1, wp_cnt=2, expected_prev_cnt=1, source_path="/tmp/keep2.png", index_file=idx)

            for bad_info in bad_cases:
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(cli_mod, "_open_client", return_value=_MalformedClient(bad_info)), mock.patch.object(
                    cli_mod, "DEFAULT_LOCK_FILE", lf
                ), mock.patch.object(
                    cli_mod, "reconcile_wallpaper_entries",
                    side_effect=lambda k, c: wpi.reconcile_wallpaper_entries(k, c, index_file=idx),
                ), redirect_stdout(out), redirect_stderr(err):
                    rc = cli_mod.main(["wp", "ls", "--json"])
                self.assertEqual(rc, 1, f"Expected failure for {bad_info}")
                self.assertEqual(len(wpi.load_wallpaper_entries("dev:BAD1", index_file=idx)), 2)

    def test_handshake_timeout_always_pushes_and_install_agent_rejects_conflicts(self) -> None:
        from moink_push.daemon import install_launch_agent

        class _TimeoutInfoBLE(MockBLEBackend):
            async def read_gatt_char(self, uuid: str) -> bytes:
                raise TimeoutError("simulated INFO timeout")

        b1 = _TimeoutInfoBLE(device_id="ID01", label="ble:MoInk-SAME")
        b2 = _TimeoutInfoBLE(device_id="ID02", label="ble:MoInk-SAME")
        img = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_RED)

        r1 = push_image_once(
            img, skip_unchanged=True,
            client_factory=lambda: MoinkBLEClient(backend=b1),
        )
        self.assertEqual(r1["action"], "pushed")
        self.assertEqual(len(b1.received_frames), 1)

        r2 = push_image_once(
            img, skip_unchanged=True,
            client_factory=lambda: MoinkBLEClient(backend=b2),
        )
        self.assertEqual(r2["action"], "pushed")
        self.assertEqual(len(b2.received_frames), 1)

        with self.assertRaises(MoinkTransportError):
            install_launch_agent(ble_addr="UUID-B", ble_name="MoInk-AAAA")
        with self.assertRaises(MoinkTransportError):
            install_launch_agent(port="/dev/cu.a", ble_name="MoInk-AAAA")
        with self.assertRaises(MoinkTransportError):
            install_launch_agent(via="usb", ble_name="MoInk-AAAA")

    def test_wp_add_show_suppressed_still_records_local_index_and_reboot_timeout_covers_quiesce(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from moink_push import cli as cli_mod
        from moink_push import wallpaper_index as wpi
        from moink_push.protocol import frame_tag64_hex

        dev = MockMoinkStream(device_id="QSK1")
        dev.suppress_wp_show = True

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            idx = td_p / "wp.json"
            lf = td_p / "push.lock"
            p_img = td_p / "wall.png"
            Image.new("RGB", (100, 140), RGB_YELLOW).save(p_img)

            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(
                cli_mod, "_open_client", side_effect=lambda _a: MoinkUSBClient(port="/dev/cu.q", stream=dev)
            ), mock.patch.object(cli_mod, "DEFAULT_LOCK_FILE", lf), mock.patch.object(
                cli_mod, "record_wallpaper_add",
                side_effect=lambda k, s, **kw: wpi.record_wallpaper_add(k, s, index_file=idx, **kw),
            ), redirect_stdout(out), redirect_stderr(err):
                rc = cli_mod.main(["wp", "add", str(p_img), "--show"])

            self.assertEqual(rc, 1)
            self.assertIn("未能立即显示", err.getvalue())
            self.assertEqual(len(dev.wallpapers), 1)
            entries = wpi.load_wallpaper_entries("dev:QSK1", index_file=idx)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["name"], "wall.png")

        seen_timeouts = []
        cli_t = MoinkUSBClient(stream=MockMoinkStream(device_id="RBT1"))

        def spy_send(cmd_bytes, timeout=4.0):
            seen_timeouts.append(timeout)
            return {"status": "ERR", "detail": "busy", "raw": "MOINK_USB ERR busy"}

        with mock.patch.object(cli_t, "_send_ctrl", side_effect=spy_send):
            with self.assertRaises(MoinkBusyError):
                cli_t.reboot()
        self.assertGreaterEqual(seen_timeouts[0], 8.0)

        self.assertEqual(frame_tag64_hex(b""), "CBF29CE484222325")
        self.assertEqual(len(frame_tag64_hex(b"MoInk-Desk")), 16)

    def test_ble_ping_timeout_not_truncated_and_keepalive_is_single_rtt_and_force_skips_ping(self) -> None:
        img_a = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_YELLOW)
        ble_dev = MockBLEBackend(device_id="BLE9")
        ping_calls = []

        class _SpyBLEClient(MoinkBLEClient):
            def ping(self, timeout: float = 30.0, *, keepalive: bool = False):
                ping_calls.append((timeout, keepalive))
                return super().ping(timeout=timeout, keepalive=keepalive)

        # 1. Push over BLE -> MUST preserve default 30s BLE pairing timeout (never truncated to 2s)
        r1 = push_image_once(
            img_a, skip_unchanged=True, keepalive_if_skipped=True,
            client_factory=lambda: _SpyBLEClient(backend=ble_dev),
        )
        self.assertEqual(r1["action"], "pushed")
        self.assertEqual(ping_calls[-1], (30.0, True))

        # 2. Second identical push with keepalive -> SINGLE ping RTT, skipped via device tag!
        ping_calls.clear()
        r2 = push_image_once(
            img_a, skip_unchanged=True, keepalive_if_skipped=True,
            client_factory=lambda: _SpyBLEClient(backend=ble_dev),
        )
        self.assertEqual(r2["action"], "skipped")
        self.assertEqual(r2["reason"], "unchanged_keepalive")
        self.assertEqual(len(ping_calls), 1)
        self.assertEqual(ping_calls[0], (30.0, True))

        # 3. Mid-refresh disp=1 MUST NOT skip even when live_tag matches
        ble_dev.disp = 1
        r3 = push_image_once(
            img_a, skip_unchanged=True,
            client_factory=lambda: _SpyBLEClient(backend=ble_dev),
        )
        self.assertEqual(r3["action"], "pushed")
        ble_dev.disp = 0

        # 4. force=True / skip_unchanged=False skips unnecessary ping RTT completely
        ping_calls.clear()
        r4 = push_image_once(
            img_a, skip_unchanged=False, force=True,
            client_factory=lambda: _SpyBLEClient(backend=ble_dev),
        )
        self.assertEqual(r4["action"], "pushed")
        self.assertEqual(ping_calls, [])


if __name__ == "__main__":
    unittest.main()
