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
    MockBLEBackend,
    MoinkBLEClient,
    create_moink_client,
)
from moink_push.collector import CustomWidget, collect_mac_snapshot
from moink_push.daemon import invalidate_push_cache, push_image_once, run_watch_loop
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
from moink_push.transport import (
    ESP32C3_PID,
    ESP32C3_VID,
    MockMoinkStream,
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

        # Daemon skip-unchanged cache test
        with tempfile.TemporaryDirectory() as td:
            cache_file = Path(td) / "last.json"
            r1 = push_image_once(
                img,
                skip_unchanged=True,
                cache_file=cache_file,
                client_factory=lambda: MoinkUSBClient(stream=mock),
            )
            self.assertEqual(r1["action"], "pushed")

            r2 = push_image_once(
                img,
                skip_unchanged=True,
                cache_file=cache_file,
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

    def test_per_device_cache_isolation_and_clear_invalidation(self) -> None:
        img = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_BLACK)
        mock_a = MockMoinkStream()
        mock_b = MockMoinkStream()

        with tempfile.TemporaryDirectory() as td:
            cache_file = Path(td) / "last.json"

            # Push identical image to device A -> pushed
            ra1 = push_image_once(
                img,
                skip_unchanged=True,
                cache_file=cache_file,
                client_factory=lambda: MoinkUSBClient(port="/dev/cu.A", stream=mock_a),
            )
            self.assertEqual(ra1["action"], "pushed")

            # Push same image to device B -> MUST NOT skip!
            rb1 = push_image_once(
                img,
                skip_unchanged=True,
                cache_file=cache_file,
                client_factory=lambda: MoinkUSBClient(port="/dev/cu.B", stream=mock_b),
            )
            self.assertEqual(rb1["action"], "pushed")

            # Push again to device A -> skipped
            ra2 = push_image_once(
                img,
                skip_unchanged=True,
                cache_file=cache_file,
                client_factory=lambda: MoinkUSBClient(port="/dev/cu.A", stream=mock_a),
            )
            self.assertEqual(ra2["action"], "skipped")

            # Clear ghosting on device A invalidates A's cache while keeping B cached
            invalidate_push_cache(device_key="/dev/cu.A", cache_file=cache_file)
            ra3 = push_image_once(
                img,
                skip_unchanged=True,
                cache_file=cache_file,
                client_factory=lambda: MoinkUSBClient(port="/dev/cu.A", stream=mock_a),
            )
            rb2 = push_image_once(
                img,
                skip_unchanged=True,
                cache_file=cache_file,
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

        with tempfile.TemporaryDirectory() as td, mock.patch("moink_push.daemon.time.sleep"):
            rc = run_watch_loop(
                lambda: img,
                interval_s=1,
                max_ticks=4,
                cache_file=Path(td) / "watch.json",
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


if __name__ == "__main__":
    unittest.main()
