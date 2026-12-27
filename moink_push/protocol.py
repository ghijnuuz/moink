"""MoInk api=2 frame packing and MOUS USB-Serial/JTAG wire protocol.

Frame format (CONTRACT.md §1–§3):
  - Header: 16 bytes, big-endian:
      [0..1]   Magic 0xA5 0x5A
      [2]      Format version = 1 (768x552 payload)
      [3]      Panel type = 0 (A0) or 1 (A1), informational
      [4..5]   Width = 768
      [6..7]   Height = 552
      [8..11]  Payload length = 105984
      [12..13] CRC-16/CCITT-FALSE of payload bytes
      [14..15] Reserved = 0
  - Payload: 768/4 * 552 = 105,984 bytes, 2bpp MSB-first, 180-degree buffer contract.
  - Portrait logical canvas (552x768) is rotated 90° clockwise to 768x552 before packing
    (matching page/src/12-render.js `packFull()`).

USB wire protocol (MOUS):
  Host -> Device: 8-byte command header:
      b"MOUS" + cmd(1B) + arg0(1B) + arg1(1B) + arg2(1B)
  Commands:
      'P' (0x50): Ping / status query
      'F' (0x46): Push frame; immediately followed by 16-byte MoInk frame header.
                  Device replies "MOINK_USB READY\\n" (or "MOINK_USB ERR ...\\n"),
                  then host streams `payload_len` bytes, device verifies CRC16 and
                  triggers async display, replying "MOINK_USB OK ...\\n".
      'C' (0x43): Configure NVS (arg0=panel, arg1=vrot, arg2=gpio_preset; 0xFF=keep).
                  Bit 7 of arg0 (0x80) also marks setup_done=1.
      'K' (0x4B): Clear ghosting asynchronously (arg0=cycles 1..4).
      'R' (0x52): Safe soft reboot via power_restart() (preserves GPIO2 self-lock).
  Device -> Host: ASCII line prefixed with "MOINK_USB ":
      "MOINK_USB PONG ver=... api=2 panel=A1 preset=2 vrot=0 disp=0 ..."
      "MOINK_USB READY"
      "MOINK_USB OK ..."
      "MOINK_USB ERR <reason>"
"""

from __future__ import annotations

import hashlib
import struct
from typing import Dict, Optional, Tuple

from PIL import Image

from .palette import indices_to_rgb_image, rgb_image_to_indices

# Device physical frame dimensions (api = 2)
DEV_W = 768
DEV_H = 552
DEV_ROW_BYTES = DEV_W // 4
DEV_PAYLOAD_LEN = DEV_ROW_BYTES * DEV_H  # 105,984 bytes
FRAME_HDR_LEN = 16
FRAME_TOTAL_LEN = FRAME_HDR_LEN + DEV_PAYLOAD_LEN  # 106,000 bytes

# Portrait editing canvas (matches page/src/10-core.js EW/EH)
PORTRAIT_W = 552
PORTRAIT_H = 768

FRAME_MAGIC = b"\xA5\x5A"
FRAME_VER = 1
PANEL_A0 = 0
PANEL_A1 = 1

# USB / BLE MOUS command protocol constants
USB_MAGIC = b"MOUS"
CMD_PING = ord("P")
CMD_FRAME = ord("F")
CMD_ABORT = ord("A")
CMD_CONFIG = ord("C")
CMD_CLEAR = ord("K")
CMD_REBOOT = ord("R")
CMD_BLESEC = ord("B")
CMD_WALLPAPER = ord("W")
BLESEC_CLEAR_PIN = 0
BLESEC_SET_PIN = 1
BLESEC_UNPAIR = 2
FRAME_TARGET_LIVE = 0
FRAME_TARGET_WALLPAPER = 1
WP_SUB_CONFIG = 0
WP_SUB_SHOW = 1
WP_SUB_DELETE = 2
WP_SUB_CLEAR = 3
WP_KEEP_U32 = 0xFFFFFFFF
WP_SLOT_NEXT = 0xFF
WP_MAX_SLOTS = 8
WP_MIN_SEC = 30
WP_MAX_SEC = 7 * 86400
ARG_KEEP = 0xFF
REPLY_PREFIX = "MOINK_USB "

# MoInk Desk BLE 5.0 GATT Service & Characteristic UUIDs
BLE_SVC_UUID = "6d6f696e-6b00-4000-8000-000000000001"
BLE_CHR_INFO_UUID = "6d6f696e-6b00-4000-8000-000000000002"
BLE_CHR_CTRL_UUID = "6d6f696e-6b00-4000-8000-000000000003"
BLE_CHR_DATA_UUID = "6d6f696e-6b00-4000-8000-000000000004"
BLE_CHR_STATUS_UUID = "6d6f696e-6b00-4000-8000-000000000005"
BLE_NAME_PREFIX = "MoInk-"


def _make_crc16_table() -> Tuple[int, ...]:
    table = []
    for i in range(256):
        c = i << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) & 0xFFFF if (c & 0x8000) else (c << 1) & 0xFFFF
        table.append(c)
    return tuple(table)


_CRC16_TABLE = _make_crc16_table()


def crc16_ccitt_false(data: bytes) -> int:
    """CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF, no reflect, no xorout)."""
    crc = 0xFFFF
    table = _CRC16_TABLE
    for b in data:
        crc = ((crc << 8) & 0xFFFF) ^ table[((crc >> 8) ^ b) & 0xFF]
    return crc


def frame_tag64_hex(data: bytes) -> str:
    """64-bit FNV-1a content tag matching firmware desk_frame_hash64() (16 uppercase hex chars)."""
    h = 0xCBF29CE484222325
    mask = 0xFFFFFFFFFFFFFFFF
    for b in data:
        h = ((h ^ b) * 0x100000001B3) & mask
    if h == 0:
        h = 1
    return f"{h:016X}"


def rotate_cw_90(indices: bytes, w: int, h: int) -> bytes:
    """Rotate flat index buffer (w x h) 90° clockwise -> (h x w).

    Exact match to page/src/12-render.js `rotateCW(idx, w, h)`:
      out[x * h + (h - 1 - y)] = idx[y * w + x]
    """
    if len(indices) != w * h:
        raise ValueError(f"Buffer size {len(indices)} != {w}*{h}")
    img = Image.frombytes("L", (w, h), indices)
    # PIL rotate(-90) / TRANSPOSE ROTATE_270 is 90° clockwise
    rot = img.transpose(Image.Transpose.ROTATE_270)
    return rot.tobytes()


def pack_2bpp_180(indices_768x552: bytes, w: int = DEV_W, h: int = DEV_H) -> bytes:
    """Pack landscape (768x552) 0..3 indices into 2bpp payload under 180° contract.

    Exact match to page/src/12-render.js `packIdx()` and tools/check_frame.py `pack_idx()`:
      row r maps from logical row (h - 1 - r)
      byte xb maps logical x = w - 4 - 4*xb .. w - 1 - 4*xb reversed into MSB..LSB
    """
    if len(indices_768x552) != w * h:
        raise ValueError(f"Expected {w * h} pixels, got {len(indices_768x552)}")
    if w % 4 != 0:
        raise ValueError("Width must be a multiple of 4")

    # Rotating the index buffer by 180° turns the reversed row/column/subpixel order
    # into a simple forward MSB-first 4-pixel pack!
    # Verify: for logical (x, y), after 180° rotation it sits at (w-1-x, h-1-y).
    # In row r = h-1-y, pixel positions 4*xb + 0..3 are logical (w-1-4*xb) .. (w-4-4*xb),
    # i.e. xa+3, xa+2, xa+1, xa -> packed into bits [7:6], [5:4], [3:2], [1:0]. Identical!
    rev = indices_768x552[::-1]
    out = bytearray((w // 4) * h)
    # Slice-based packing in Python is ~40x faster than nested loops
    p0 = rev[0::4]
    p1 = rev[1::4]
    p2 = rev[2::4]
    p3 = rev[3::4]
    for i in range(len(out)):
        out[i] = ((p0[i] & 3) << 6) | ((p1[i] & 3) << 4) | ((p2[i] & 3) << 2) | (p3[i] & 3)
    return bytes(out)


def build_frame_header(
    payload: bytes,
    panel: int = PANEL_A1,
    width: int = DEV_W,
    height: int = DEV_H,
    version: int = FRAME_VER,
) -> bytes:
    """Build the 16-byte big-endian MoInk frame header."""
    crc = crc16_ccitt_false(payload)
    return struct.pack(
        ">2sBBHHIHH",
        FRAME_MAGIC,
        version,
        panel & 0xFF,
        width,
        height,
        len(payload),
        crc,
        0,
    )


def parse_frame_header(hdr: bytes) -> Dict[str, int]:
    """Parse and validate a 16-byte MoInk frame header."""
    if len(hdr) != FRAME_HDR_LEN:
        raise ValueError(f"Header must be {FRAME_HDR_LEN} bytes")
    magic, ver, panel, w, h, length, crc, rsv = struct.unpack(">2sBBHHIHH", hdr)
    if magic != FRAME_MAGIC:
        raise ValueError(f"Bad frame magic: {magic!r}")
    if ver != FRAME_VER:
        raise ValueError(f"Unsupported frame version: {ver}")
    if w != DEV_W or h != DEV_H or length != DEV_PAYLOAD_LEN:
        raise ValueError(f"Unsupported geometry: {w}x{h} ({length} B)")
    return {
        "version": ver,
        "panel": panel,
        "width": w,
        "height": h,
        "length": length,
        "crc": crc,
        "reserved": rsv,
    }


def encode_image_to_frame(
    img: Image.Image,
    dither: str = "none",
    panel: int = PANEL_A1,
    portrait: Optional[bool] = None,
) -> bytes:
    """Encode a 552x768 (portrait) or 768x552 (landscape) PIL Image to a MoInk frame.

    Returns 106,000 bytes (16-byte header + 105,984-byte 2bpp payload).
    """
    w, h = img.size
    if portrait is None:
        if (w, h) == (PORTRAIT_W, PORTRAIT_H):
            portrait = True
        elif (w, h) == (DEV_W, DEV_H):
            portrait = False
        else:
            raise ValueError(
                f"Image must be {PORTRAIT_W}x{PORTRAIT_H} (portrait) or "
                f"{DEV_W}x{DEV_H} (landscape), got {w}x{h}"
            )

    if portrait:
        if (w, h) != (PORTRAIT_W, PORTRAIT_H):
            raise ValueError(f"Portrait image must be {PORTRAIT_W}x{PORTRAIT_H}, got {w}x{h}")
        idx_portrait = rgb_image_to_indices(img, dither=dither)
        idx_dev = rotate_cw_90(idx_portrait, PORTRAIT_W, PORTRAIT_H)
    else:
        if (w, h) != (DEV_W, DEV_H):
            raise ValueError(f"Landscape image must be {DEV_W}x{DEV_H}, got {w}x{h}")
        idx_dev = rgb_image_to_indices(img, dither=dither)

    payload = pack_2bpp_180(idx_dev, DEV_W, DEV_H)
    hdr = build_frame_header(payload, panel=panel)
    return hdr + payload


def decode_frame_to_image(
    frame: bytes, portrait: bool = True, simulate_eink: bool = False
) -> Image.Image:
    """Decode a 106,000-byte MoInk frame back into a PIL RGB image (for verification)."""
    info = parse_frame_header(frame[:FRAME_HDR_LEN])
    payload = frame[FRAME_HDR_LEN:]
    if len(payload) != info["length"]:
        raise ValueError(f"Payload truncated: {len(payload)} != {info['length']}")
    got_crc = crc16_ccitt_false(payload)
    if got_crc != info["crc"]:
        raise ValueError(f"CRC mismatch: 0x{got_crc:04X} != 0x{info['crc']:04X}")

    rev = bytearray(DEV_W * DEV_H)
    pos = 0
    for b in payload:
        rev[pos] = (b >> 6) & 3
        rev[pos + 1] = (b >> 4) & 3
        rev[pos + 2] = (b >> 2) & 3
        rev[pos + 3] = b & 3
        pos += 4
    idx_dev = bytes(rev[::-1])
    img_dev = indices_to_rgb_image(idx_dev, DEV_W, DEV_H, simulate_eink=simulate_eink)
    if portrait:
        # Inverse of 90° CW is 90° CCW (ROTATE_90)
        return img_dev.transpose(Image.Transpose.ROTATE_90)
    return img_dev


def frame_payload_sha256(frame: bytes) -> str:
    """Hash only the 2bpp pixel payload (independent of header panel/reserved bytes)."""
    return hashlib.sha256(frame[FRAME_HDR_LEN:]).hexdigest()


# ---- USB MOUS command builders & reply parser ----

def build_usb_cmd(cmd: int, arg0: int = 0, arg1: int = 0, arg2: int = 0) -> bytes:
    """Build an 8-byte MOUS command packet."""
    return struct.pack(">4sBBBB", USB_MAGIC, cmd & 0xFF, arg0 & 0xFF, arg1 & 0xFF, arg2 & 0xFF)


def parse_reply_line(line: str) -> Optional[Dict[str, str]]:
    """Parse a 'MOINK_USB <STATUS> [k=v ...]' line. Returns None if not a protocol line."""
    text = line.strip()
    if not text.startswith(REPLY_PREFIX):
        return None
    rest = text[len(REPLY_PREFIX):].strip()
    if not rest:
        return None
    parts = rest.split()
    out: Dict[str, str] = {"status": parts[0], "raw": text}
    extras = []
    for tok in parts[1:]:
        if "=" in tok:
            k, v = tok.split("=", 1)
            out[k] = v
        else:
            extras.append(tok)
    if extras:
        out["detail"] = " ".join(extras)
    return out
