"""4-color BWRY e-ink palette, quantization, and dithering helpers.

Color code contract (MoInk api = 2, CONTRACT.md §2):
  0 -> Black  (0, 0, 0)
  1 -> White  (255, 255, 255)
  2 -> Yellow (255, 255, 0)
  3 -> Red    (255, 0, 0)
"""

from __future__ import annotations

from typing import Tuple

from PIL import Image

# Color indices (2bpp contract)
IDX_BLACK = 0
IDX_WHITE = 1
IDX_YELLOW = 2
IDX_RED = 3

# Exact RGB values used for drawing and packing
RGB_BLACK: Tuple[int, int, int] = (0, 0, 0)
RGB_WHITE: Tuple[int, int, int] = (255, 255, 255)
RGB_YELLOW: Tuple[int, int, int] = (255, 255, 0)
RGB_RED: Tuple[int, int, int] = (255, 0, 0)

PALETTE_RGB = (RGB_BLACK, RGB_WHITE, RGB_YELLOW, RGB_RED)

# Visual simulation palette approximating real 4-color BWRY reflective e-ink paper
EINK_SIM_RGB = (
    (28, 28, 32),      # ink black (matte charcoal)
    (241, 238, 229),   # warm e-ink paper white
    (226, 184, 42),    # pigment yellow
    (184, 48, 40),     # pigment red
)


def _make_pil_palette_image(palette_rgb=PALETTE_RGB) -> Image.Image:
    """Create a 4-color 'P' mode reference image for PIL.Image.quantize()."""
    pal_img = Image.new("P", (1, 1))
    flat = []
    for r, g, b in palette_rgb:
        flat.extend([r, g, b])
    # Pad remaining 252 palette slots with black so indices stay 0..3
    flat.extend([0, 0, 0] * (256 - len(palette_rgb)))
    pal_img.putpalette(flat)
    return pal_img


_PAL_IMG = _make_pil_palette_image(PALETTE_RGB)


def rgb_image_to_indices(img: Image.Image, dither: str = "none") -> bytes:
    """Convert an RGB PIL Image into a flat bytes array of palette indices 0..3.

    dither:
      - "none": exact nearest-color snap (best for crisp UI / text / vector cards)
      - "floyd": Floyd-Steinberg error diffusion (fast C implementation in Pillow)
      - "atkinson": Atkinson error diffusion (classic crisp e-ink photo look)
    """
    rgb = img.convert("RGB")
    mode = (dither or "none").lower()

    if mode == "none":
        q = rgb.quantize(palette=_PAL_IMG, dither=Image.Dither.NONE)
        return q.tobytes()

    if mode in ("floyd", "floyd-steinberg", "fs"):
        q = rgb.quantize(palette=_PAL_IMG, dither=Image.Dither.FLOYDSTEINBERG)
        return q.tobytes()

    if mode == "atkinson":
        return _quantize_atkinson(rgb)

    raise ValueError(f"Unsupported dither mode: {dither!r}")


def _quantize_atkinson(rgb: Image.Image) -> bytes:
    """Atkinson error diffusion onto the 4-color BWRY palette.

    Spreads 6/8 of quantization error to 6 neighbors, keeping highlights clean
    and avoiding muddy speckle on 4-color e-ink displays.
    """
    w, h = rgb.size
    raw = rgb.tobytes()
    buf = [float(v) for v in raw]
    out = bytearray(w * h)
    pal = PALETTE_RGB

    for y in range(h):
        row_off = y * w
        for x in range(w):
            p = (row_off + x) * 3
            r = buf[p]
            g = buf[p + 1]
            b = buf[p + 2]

            best = 0
            best_d = 1e18
            for i in range(4):
                pr, pg, pb = pal[i]
                dr = r - pr
                dg = g - pg
                db = b - pb
                d = dr * dr + dg * dg + db * db
                if d < best_d:
                    best_d = d
                    best = i

            out[row_off + x] = best
            pr, pg, pb = pal[best]
            er = (r - pr) * 0.125
            eg = (g - pg) * 0.125
            eb = (b - pb) * 0.125

            # 6 neighbors at 1/8 each: (x+1,y), (x+2,y), (x-1,y+1), (x,y+1), (x+1,y+1), (x,y+2)
            if x + 1 < w:
                q = p + 3
                buf[q] += er; buf[q + 1] += eg; buf[q + 2] += eb
                if x + 2 < w:
                    q2 = p + 6
                    buf[q2] += er; buf[q2 + 1] += eg; buf[q2 + 2] += eb
            if y + 1 < h:
                r1 = (row_off + w + x) * 3
                if x > 0:
                    q = r1 - 3
                    buf[q] += er; buf[q + 1] += eg; buf[q + 2] += eb
                buf[r1] += er; buf[r1 + 1] += eg; buf[r1 + 2] += eb
                if x + 1 < w:
                    q = r1 + 3
                    buf[q] += er; buf[q + 1] += eg; buf[q + 2] += eb
                if y + 2 < h:
                    r2 = (row_off + 2 * w + x) * 3
                    buf[r2] += er; buf[r2 + 1] += eg; buf[r2 + 2] += eb

    return bytes(out)


def indices_to_rgb_image(
    indices: bytes, width: int, height: int, simulate_eink: bool = False
) -> Image.Image:
    """Reconstruct an RGB PIL Image from flat 0..3 palette indices."""
    if len(indices) != width * height:
        raise ValueError(f"Expected {width * height} indices, got {len(indices)}")
    pal = EINK_SIM_RGB if simulate_eink else PALETTE_RGB
    p_img = Image.frombytes("P", (width, height), indices)
    flat = []
    for r, g, b in pal:
        flat.extend([r, g, b])
    flat.extend([0, 0, 0] * (256 - len(pal)))
    p_img.putpalette(flat)
    return p_img.convert("RGB")
