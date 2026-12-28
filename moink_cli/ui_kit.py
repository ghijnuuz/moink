"""Shared 4-color BWRY e-ink UI drawing & image preparation primitives for MoInk.

All helpers output strictly the 4 MoInk colors (Black / White / Yellow / Red)
with crisp 1-bit thresholded text, e-ink reflective paper preview simulation,
and local photo dithering so mixed text + photo layouts stay razor-sharp.
"""

from __future__ import annotations

import glob
import math
import os
from functools import lru_cache
from pathlib import Path
from typing import List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .palette import (
    RGB_BLACK,
    RGB_RED,
    RGB_WHITE,
    RGB_YELLOW,
    indices_to_rgb_image,
    rgb_image_to_indices,
)
from .protocol import DEV_H, DEV_W, PORTRAIT_H, PORTRAIT_W

DIN_ALTERNATE_BOLD = "/System/Library/Fonts/Supplemental/DIN Alternate Bold.ttf"
_CJK_FONT_CANDIDATES: Optional[Tuple[str, ...]] = None


def _discover_cjk_fonts() -> Tuple[str, ...]:
    global _CJK_FONT_CANDIDATES
    if _CJK_FONT_CANDIDATES is not None:
        return _CJK_FONT_CANDIDATES

    paths: List[str] = []
    for pat in (
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/AssetsV2/com_apple_MobileAsset_Font*/**/PingFang.ttc",
    ):
        paths.extend(sorted(glob.glob(pat, recursive=True)))

    paths.extend(
        [
            "/System/Library/Fonts/Hiragino Sans GB.ttc",
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/System/Library/Fonts/STHeiti Light.ttc",
            "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        ]
    )
    _CJK_FONT_CANDIDATES = tuple(p for p in paths if os.path.exists(p))
    return _CJK_FONT_CANDIDATES


def _discover_mono_fonts() -> Tuple[str, ...]:
    cands = [
        "/System/Library/Fonts/Menlo.ttc",
        "/System/Library/Fonts/SFNSMono.ttf",
        "/System/Library/Fonts/Monaco.ttf",
        "/System/Library/Fonts/Avenir Next.ttc",
    ]
    return tuple(p for p in cands if os.path.exists(p))


@lru_cache(maxsize=64)
def get_cjk_font(size: int, weight: str = "regular") -> ImageFont.FreeTypeFont:
    """Load macOS PingFang SC (regular / medium / semibold) with safe fallbacks."""
    want_styles = {
        "regular": ("Regular",),
        "medium": ("Medium", "Regular"),
        "semibold": ("Semibold", "Medium"),
        "bold": ("Semibold", "Medium"),
    }.get(weight.lower(), ("Regular",))

    for path in _discover_cjk_fonts():
        base = os.path.basename(path)
        if base == "PingFang.ttc":
            for target in want_styles:
                for idx in range(0, 24):
                    try:
                        f = ImageFont.truetype(path, size=size, index=idx)
                        fam, sty = f.getname()
                        if "SC" in fam and sty == target:
                            return f
                    except Exception:
                        break
        elif base == "Hiragino Sans GB.ttc":
            indices = [1, 0] if weight in ("semibold", "bold", "medium") else [0]
            for idx in indices:
                try:
                    return ImageFont.truetype(path, size=size, index=idx)
                except Exception:
                    continue
        else:
            try:
                return ImageFont.truetype(path, size=size, index=0)
            except Exception:
                continue
    return ImageFont.load_default()


@lru_cache(maxsize=48)
def get_num_font(size: int) -> ImageFont.FreeTypeFont:
    """Load DIN Alternate Bold for crisp ASCII numerals/symbols (fallback: PingFang Semibold)."""
    if os.path.exists(DIN_ALTERNATE_BOLD):
        try:
            return ImageFont.truetype(DIN_ALTERNATE_BOLD, size=size)
        except Exception:
            pass
    return get_cjk_font(size, "semibold")


@lru_cache(maxsize=48)
def get_mono_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    """Load crisp monospace font (ASCII digits/timestamps)."""
    for path in _discover_mono_fonts():
        indices = [1, 0] if (bold and path.endswith("Menlo.ttc")) else [0]
        for idx in indices:
            try:
                return ImageFont.truetype(path, size=size, index=idx)
            except Exception:
                continue
    return get_cjk_font(size, "semibold" if bold else "regular")


def text_size(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont) -> Tuple[int, int]:
    if not text:
        return (0, 0)
    box = draw.textbbox((0, 0), text, font=font)
    return int(box[2] - box[0]), int(box[3] - box[1])


def truncate_text(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_w: int
) -> str:
    if not text or text_size(draw, text, font)[0] <= max_w:
        return text
    ell = "…"
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if text_size(draw, text[:mid] + ell, font)[0] <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + ell


def draw_sharp_text(
    canvas: Image.Image,
    xy: Tuple[int, int],
    text: str,
    font: ImageFont.FreeTypeFont,
    fill: Tuple[int, int, int],
    anchor: str = "lt",
    threshold: Optional[int] = None,
) -> None:
    """Render text via a thresholded 1-bit alpha mask into exact 4-color palette."""
    if not text:
        return
    if threshold is None:
        sz = getattr(font, "size", 18)
        if fill == RGB_WHITE:
            threshold = 96
        elif sz <= 16:
            threshold = 104
        else:
            threshold = 112
    tmp = ImageDraw.Draw(canvas)
    bbox = tmp.textbbox(xy, text, font=font, anchor=anchor)
    x0, y0, x1, y1 = int(bbox[0]) - 2, int(bbox[1]) - 2, int(bbox[2]) + 2, int(bbox[3]) + 2
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        return
    mask = Image.new("L", (w, h), 0)
    md = ImageDraw.Draw(mask)
    md.text((xy[0] - x0, xy[1] - y0), text, font=font, fill=255, anchor=anchor)
    hard = mask.point(lambda a: 255 if a >= threshold else 0, mode="1")
    canvas.paste(fill, (x0, y0), hard)


def draw_card(
    draw: ImageDraw.ImageDraw,
    box: Tuple[int, int, int, int],
    fill: Tuple[int, int, int] = RGB_WHITE,
    outline: Tuple[int, int, int] = RGB_BLACK,
    radius: int = 16,
    width: int = 2,
) -> None:
    draw.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=width)


def draw_pill(
    img: Image.Image,
    draw: ImageDraw.ImageDraw,
    x: int,
    cy: int,
    text: str,
    font: ImageFont.FreeTypeFont,
    bg: Tuple[int, int, int],
    fg: Tuple[int, int, int],
    outline: Optional[Tuple[int, int, int]] = None,
    pad_x: int = 10,
    pad_y: int = 4,
    radius: int = 7,
    align: str = "left",
    fixed_w: Optional[int] = None,
    fixed_h: Optional[int] = None,
) -> Tuple[int, int]:
    """Draw a crisp rounded badge vertically centered on `cy`."""
    tw, th = text_size(draw, text, font)
    pw = fixed_w if fixed_w is not None else (tw + pad_x * 2)
    ph = fixed_h if fixed_h is not None else (th + pad_y * 2 + 2)
    if align == "right":
        x0 = x - pw
    elif align == "center":
        x0 = x - pw // 2
    else:
        x0 = x
    y0 = cy - ph // 2
    draw.rounded_rectangle(
        (x0, y0, x0 + pw, y0 + ph),
        radius=radius,
        fill=bg,
        outline=outline if outline is not None else bg,
        width=2 if outline is not None else 0,
    )
    draw_sharp_text(img, (x0 + pw // 2, cy), text, font, fg, anchor="mm")
    return pw, ph


def draw_solid_progress_bar(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    w: int,
    h: int,
    used_pct: float,
    fill_color: Tuple[int, int, int],
    time_pct: Optional[float] = None,
) -> None:
    """Draw a continuous solid progress bar with optional elapsed-time marker (▼ + tick)."""
    used_pct = max(0.0, min(100.0, float(used_pct)))
    draw.rounded_rectangle((x, y, x + w, y + h), radius=6, fill=RGB_WHITE, outline=RGB_BLACK, width=2)

    inner_x0 = x + 2
    inner_y0 = y + 2
    inner_x1 = x + w - 2
    inner_y1 = y + h - 2
    inner_w = inner_x1 - inner_x0

    fill_w = int(round(inner_w * (used_pct / 100.0)))
    if used_pct > 0 and fill_w < 4:
        fill_w = 4
    if fill_w > 0:
        fx1 = min(inner_x1, inner_x0 + fill_w)
        draw.rectangle((inner_x0, inner_y0, fx1, inner_y1), fill=fill_color)
        if fx1 < inner_x1:
            draw.line((fx1, inner_y0, fx1, inner_y1), fill=RGB_BLACK, width=2)
        draw.rounded_rectangle((x, y, x + w, y + h), radius=6, fill=None, outline=RGB_BLACK, width=2)

    if time_pct is not None:
        tp = max(0.0, min(100.0, float(time_pct)))
        tx = inner_x0 + int(round(inner_w * (tp / 100.0)))
        tx = max(inner_x0 + 4, min(inner_x1 - 4, tx))
        draw.polygon([(tx - 5, y - 7), (tx + 5, y - 7), (tx, y - 1)], fill=RGB_BLACK)
        inside_fill = tx <= (inner_x0 + fill_w)
        tick_col = RGB_WHITE if (inside_fill and fill_color in (RGB_BLACK, RGB_RED)) else RGB_BLACK
        draw.line((tx, inner_y0 + 1, tx, inner_y1 - 1), fill=tick_col, width=2)


def draw_clean_header(
    img: Image.Image,
    draw: ImageDraw.ImageDraw,
    *,
    title: str,
    updated_at: str = "",
    margin: int = 18,
) -> int:
    """Minimalist 3.98-inch header: big left title, right update time, 2px rule. Returns rule bottom Y."""
    w = img.width
    f_title = get_cjk_font(28, "semibold")
    f_meta_cjk = get_cjk_font(20, "regular")
    f_meta_num = get_mono_font(20, bold=False)

    cy = 39
    right_reserve = 0
    if updated_at:
        num_w, _ = text_size(draw, updated_at, f_meta_num)
        lbl_w, _ = text_size(draw, "更新", f_meta_cjk)
        right_reserve = num_w + lbl_w + 18
        draw_sharp_text(img, (w - margin, cy + 2), updated_at, f_meta_num, RGB_BLACK, anchor="rm")
        draw_sharp_text(img, (w - margin - num_w - 5, cy + 2), "更新", f_meta_cjk, RGB_BLACK, anchor="rm")

    max_title_w = max(120, w - 2 * margin - right_reserve)
    draw_sharp_text(img, (margin, cy), truncate_text(draw, title, f_title, max_title_w), f_title, RGB_BLACK, anchor="lm")
    draw.rectangle((margin, 66, w - margin, 68), fill=RGB_BLACK)
    return 68


def draw_weather_icon(
    draw: ImageDraw.ImageDraw,
    kind: str,
    cx: int,
    cy: int,
    size: int,
) -> None:
    """Draw bold geometric 4-color weather icon (sun/partly_cloudy/cloudy/rain/snow/thunder/haze)."""
    r_base = size * 0.42
    lw = 3 if size >= 52 else 2

    def _sun(sx: float, sy: float, sr: float, rays: int = 8) -> None:
        r_in = sr + (4 if size >= 60 else 3)
        r_out = sr + (12 if size >= 60 else 8)
        for i in range(rays):
            ang = math.radians(i * (360 / rays))
            x0 = int(round(sx + math.cos(ang) * r_in))
            y0 = int(round(sy + math.sin(ang) * r_in))
            x1 = int(round(sx + math.cos(ang) * r_out))
            y1 = int(round(sy + math.sin(ang) * r_out))
            draw.line((x0, y0, x1, y1), fill=RGB_BLACK, width=lw)
        draw.ellipse(
            (int(sx - sr), int(sy - sr), int(sx + sr), int(sy + sr)),
            fill=RGB_YELLOW, outline=RGB_BLACK, width=lw,
        )

    def _cloud(kx: float, ky: float, cw: float, ch: float, fill: Tuple[int, int, int] = RGB_WHITE) -> None:
        lobe_l = (kx - cw * 0.28, ky + ch * 0.05, cw * 0.24)
        lobe_m = (kx - cw * 0.02, ky - ch * 0.16, cw * 0.30)
        lobe_r = (kx + cw * 0.27, ky + ch * 0.08, cw * 0.22)
        bot_y = ky + ch * 0.30
        for bx, by, br in (lobe_l, lobe_m, lobe_r):
            draw.ellipse((bx - br, by - br, bx + br, by + br), fill=RGB_BLACK)
        draw.rectangle((lobe_l[0], lobe_l[1], lobe_r[0], bot_y), fill=RGB_BLACK)
        for bx, by, br in (lobe_l, lobe_m, lobe_r):
            ir = max(1, br - lw)
            draw.ellipse((bx - ir, by - ir, bx + ir, by + ir), fill=fill)
        draw.rectangle((lobe_l[0], lobe_l[1] - lw, lobe_r[0], bot_y - lw), fill=fill)

    k = (kind or "cloudy").lower()
    if k in ("sun", "clear"):
        _sun(cx, cy, r_base * 0.58, rays=8)
    elif k in ("partly_cloudy", "mostly_clear"):
        _sun(cx - size * 0.13, cy - size * 0.15, r_base * 0.46, rays=8)
        _cloud(cx + size * 0.08, cy + size * 0.14, size * 0.70, size * 0.48)
    elif k in ("cloudy", "overcast"):
        _cloud(cx, cy, size * 0.76, size * 0.50)
    elif k == "rain":
        _cloud(cx, cy - size * 0.12, size * 0.74, size * 0.46)
        drop_y0 = int(cy + size * 0.14)
        drop_len = int(size * 0.22)
        for idx, ox in enumerate((-0.20, 0.0, 0.20)):
            dx = int(cx + size * ox)
            col = RGB_RED if idx == 1 else RGB_BLACK
            draw.line((dx, drop_y0, dx - int(size * 0.07), drop_y0 + drop_len), fill=col, width=lw)
    elif k == "snow":
        _cloud(cx, cy - size * 0.14, size * 0.74, size * 0.44)
        fl_y = int(cy + size * 0.24)
        r = max(2, int(size * 0.055))
        for idx, ox in enumerate((-0.22, 0.0, 0.22)):
            fx = int(cx + size * ox)
            col = RGB_RED if idx == 1 else RGB_BLACK
            draw.ellipse((fx - r, fl_y - r, fx + r, fl_y + r), fill=col)
    elif k == "thunder":
        _cloud(cx, cy - size * 0.14, size * 0.74, size * 0.44)
        bx, by = cx, int(cy + size * 0.06)
        s = size * 0.26
        bolt = [
            (bx + s * 0.15, by),
            (bx - s * 0.35, by + s * 0.60),
            (bx + s * 0.05, by + s * 0.60),
            (bx - s * 0.20, by + s * 1.25),
            (bx + s * 0.45, by + s * 0.42),
            (bx + s * 0.05, by + s * 0.42),
        ]
        draw.polygon(bolt, fill=RGB_RED, outline=RGB_BLACK)
    elif k in ("haze", "fog"):
        bar_w = int(size * 0.72)
        bar_h = max(3, int(size * 0.09))
        for i, (ox, col) in enumerate(((-4, RGB_BLACK), (6, RGB_YELLOW), (-2, RGB_BLACK), (4, RGB_BLACK))):
            by = int(cy - size * 0.28 + i * size * 0.18)
            x0 = cx - bar_w // 2 + ox
            draw.rounded_rectangle((x0, by, x0 + bar_w, by + bar_h), radius=2, fill=col, outline=RGB_BLACK, width=1)
    else:
        _cloud(cx, cy, size * 0.76, size * 0.50)


def paste_photo(
    canvas: Image.Image,
    box: Tuple[int, int, int, int],
    src_img: Image.Image,
    *,
    fit: str = "cover",
    dither: str = "atkinson",
) -> None:
    """Locally quantize/dither a photo into strict 4 colors and paste onto a crisp UI canvas."""
    x0, y0, x1, y1 = box
    tw, th = x1 - x0, y1 - y0
    if tw <= 0 or th <= 0:
        return
    src = ImageOps.exif_transpose(src_img).convert("RGB")
    if fit == "cover":
        fitted = ImageOps.fit(src, (tw, th), method=Image.Resampling.LANCZOS)
    elif fit == "contain":
        fitted = Image.new("RGB", (tw, th), RGB_WHITE)
        c = ImageOps.contain(src, (tw, th), method=Image.Resampling.LANCZOS)
        fitted.paste(c, ((tw - c.width) // 2, (th - c.height) // 2))
    else:
        fitted = src.resize((tw, th), Image.Resampling.LANCZOS)
    idx = rgb_image_to_indices(fitted, dither=dither)
    q_img = indices_to_rgb_image(idx, tw, th, simulate_eink=False)
    canvas.paste(q_img, (x0, y0))


def prepare_arbitrary_image(
    path: str,
    portrait: bool = True,
    fit: str = "cover",
    dither: str = "atkinson",
) -> Tuple[Image.Image, str]:
    """Load any local PNG/JPG/WebP image, resize/crop to target size, and quantize to 4 colors.

    Returns (4-color RGB PIL Image, effective dither mode 'none' since already quantized).
    """
    target = (PORTRAIT_W, PORTRAIT_H) if portrait else (DEV_W, DEV_H)
    src = Image.open(Path(path).expanduser())
    src = ImageOps.exif_transpose(src).convert("RGB")

    if fit == "cover":
        fitted = ImageOps.fit(src, target, method=Image.Resampling.LANCZOS)
    elif fit == "contain":
        fitted = Image.new("RGB", target, RGB_WHITE)
        contained = ImageOps.contain(src, target, method=Image.Resampling.LANCZOS)
        ox = (target[0] - contained.width) // 2
        oy = (target[1] - contained.height) // 2
        fitted.paste(contained, (ox, oy))
    else:
        fitted = src.resize(target, Image.Resampling.LANCZOS)

    idx = rgb_image_to_indices(fitted, dither=dither)
    quantized = indices_to_rgb_image(idx, target[0], target[1], simulate_eink=False)
    return quantized, "none"


def make_eink_preview(img_4color: Image.Image) -> Image.Image:
    """Create a realistic reflective e-ink paper preview from a 4-color RGB image."""
    idx = rgb_image_to_indices(img_4color, dither="none")
    return indices_to_rgb_image(idx, img_4color.width, img_4color.height, simulate_eink=True)


def new_portrait_canvas() -> Tuple[Image.Image, ImageDraw.ImageDraw]:
    img = Image.new("RGB", (PORTRAIT_W, PORTRAIT_H), RGB_WHITE)
    return img, ImageDraw.Draw(img)
