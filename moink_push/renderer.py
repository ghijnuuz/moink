"""Crisp 4-color BWRY e-ink renderer for MoInk (552x768 portrait / 768x552 landscape).

Designed specifically for reflective 4-color (Black / White / Yellow / Red) e-ink:
  - Uses sharp bitmap-snapped typography (no blurry gray anti-aliasing halos)
  - Strong typographic hierarchy, crisp 2px borders, deliberate yellow/red accents
  - Renders Mac system metrics + frontmost app + top processes OR pluggable custom widgets
  - Also supports pushing arbitrary local images with Atkinson/Floyd-Steinberg dithering
"""

from __future__ import annotations

import glob
import os
from functools import lru_cache
from pathlib import Path
from typing import List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .collector import WEEKDAY_ZH, MacSnapshot, format_rate, format_uptime
from .palette import (
    RGB_BLACK,
    RGB_RED,
    RGB_WHITE,
    RGB_YELLOW,
    indices_to_rgb_image,
    rgb_image_to_indices,
)
from .protocol import DEV_H, DEV_W, PORTRAIT_H, PORTRAIT_W

# Font discovery on macOS (PingFang SC in AssetsV2, Hiragino Sans GB, STHeiti, Menlo)
_CJK_FONT_CANDIDATES: Optional[Tuple[str, ...]] = None


def _discover_cjk_fonts() -> Tuple[str, ...]:
    global _CJK_FONT_CANDIDATES
    if _CJK_FONT_CANDIDATES is not None:
        return _CJK_FONT_CANDIDATES

    paths: List[str] = []
    # Modern macOS stores PingFang.ttc under MobileAsset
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
def load_font(size: int, bold: bool = False, mono: bool = False) -> ImageFont.FreeTypeFont:
    """Load a crisp CJK or monospace font on macOS with safe fallback."""
    if mono:
        for p in _discover_mono_fonts():
            # Menlo.ttc index 1 is Bold, index 0 is Regular
            for idx in ([1, 0] if bold and p.endswith("Menlo.ttc") else [0]):
                try:
                    return ImageFont.truetype(p, size=size, index=idx)
                except Exception:
                    continue

    for p in _discover_cjk_fonts():
        # PingFang.ttc: look for SC Semibold/Medium/Regular face
        indices: List[int] = []
        if os.path.basename(p) == "PingFang.ttc":
            # In macOS PingFang.ttc: SC faces are typically indices 2 (Regular), 8 (Medium), 14 (Semibold)
            # Probe names safely below.
            for idx in range(0, 18):
                try:
                    f = ImageFont.truetype(p, size=size, index=idx)
                    fam, sty = f.getname()
                    if "SC" in fam:
                        if bold and ("Semibold" in sty or "Medium" in sty):
                            return f
                        if not bold and ("Regular" in sty or "Medium" in sty):
                            return f
                except Exception:
                    break
        elif os.path.basename(p) == "Hiragino Sans GB.ttc":
            indices = [1, 0] if bold else [0]
        else:
            indices = [0]

        for idx in indices:
            try:
                return ImageFont.truetype(p, size=size, index=idx)
            except Exception:
                continue

    return ImageFont.load_default()


def _text_w(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont) -> int:
    box = draw.textbbox((0, 0), text, font=font)
    return int(box[2] - box[0])


def _truncate(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_w: int
) -> str:
    if not text or _text_w(draw, text, font) <= max_w:
        return text
    ell = "…"
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _text_w(draw, text[:mid] + ell, font) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + ell


def _draw_sharp_text(
    canvas: Image.Image,
    xy: Tuple[int, int],
    text: str,
    font: ImageFont.FreeTypeFont,
    fill: Tuple[int, int, int],
    anchor: str = "lt",
) -> None:
    """Render text via an antialiased alpha mask thresholded cleanly into exact palette color.

    Direct `fontmode='1'` often drops thin Chinese strokes at 14-20px; thresholded alpha
    at ~112 preserves crisp CJK strokes with zero colored fringe on 4-color e-ink!
    """
    if not text:
        return
    tmp = ImageDraw.Draw(canvas)
    bbox = tmp.textbbox(xy, text, font=font, anchor=anchor)
    x0, y0, x1, y1 = int(bbox[0]) - 2, int(bbox[1]) - 2, int(bbox[2]) + 2, int(bbox[3]) + 2
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        return
    mask = Image.new("L", (w, h), 0)
    md = ImageDraw.Draw(mask)
    md.text((xy[0] - x0, xy[1] - y0), text, font=font, fill=255, anchor=anchor)
    # Threshold alpha to crisp 1-bit mask (108 keeps CJK thin horizontals intact)
    hard = mask.point(lambda a: 255 if a >= 108 else 0, mode="1")
    canvas.paste(fill, (x0, y0), hard)


def _accent_for_pct(pct: float, warn: float = 65.0, crit: float = 85.0) -> Tuple[int, int, int]:
    if pct >= crit:
        return RGB_RED
    if pct >= warn:
        return RGB_YELLOW
    return RGB_BLACK


def _accent_name_to_rgb(name: str) -> Tuple[int, int, int]:
    n = (name or "").lower()
    if n in ("red", "alert", "danger", "r"):
        return RGB_RED
    if n in ("yellow", "warn", "gold", "y"):
        return RGB_YELLOW
    return RGB_BLACK


def _draw_segmented_bar(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    w: int,
    h: int,
    pct: float,
    fill_color: Tuple[int, int, int],
    segments: int = 12,
    gap: int = 3,
) -> None:
    """Draw a crisp segmented e-ink progress bar (looks cleaner than dithering)."""
    pct = max(0.0, min(100.0, pct))
    filled = int(round((pct / 100.0) * segments))
    if pct > 0 and filled == 0:
        filled = 1
    seg_w = (w - gap * (segments - 1)) / segments
    for i in range(segments):
        sx0 = int(round(x + i * (seg_w + gap)))
        sx1 = int(round(x + (i + 1) * seg_w + i * gap))
        if i < filled:
            draw.rectangle((sx0, y, sx1, y + h), fill=fill_color, outline=RGB_BLACK, width=1)
        else:
            draw.rectangle((sx0, y, sx1, y + h), fill=RGB_WHITE, outline=RGB_BLACK, width=1)


def _draw_card(
    draw: ImageDraw.ImageDraw,
    box: Tuple[int, int, int, int],
    fill: Tuple[int, int, int] = RGB_WHITE,
    outline: Tuple[int, int, int] = RGB_BLACK,
    radius: int = 14,
    width: int = 2,
) -> None:
    draw.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=width)


def _draw_badge(
    img: Image.Image,
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    bg: Tuple[int, int, int],
    fg: Tuple[int, int, int],
    font: ImageFont.FreeTypeFont,
    pad_x: int = 10,
    pad_y: int = 4,
    outline: Optional[Tuple[int, int, int]] = None,
) -> int:
    tw = _text_w(draw, text, font)
    box = draw.textbbox((0, 0), text, font=font)
    th = int(box[3] - box[1])
    w = tw + pad_x * 2
    h = th + pad_y * 2 + 2
    draw.rounded_rectangle(
        (x, y, x + w, y + h),
        radius=7,
        fill=bg,
        outline=outline or bg,
        width=2 if outline else 0,
    )
    _draw_sharp_text(img, (x + w // 2, y + h // 2), text, font, fg, anchor="mm")
    return w


def render_mac_dashboard(snap: MacSnapshot, landscape: bool = False) -> Image.Image:
    """Render a crisp 4-color Mac desktop monitor dashboard.

    Default size: 552x768 portrait (matches MoInk vertical stand / MagSafe).
    """
    if landscape:
        return _render_dashboard_landscape(snap)
    return _render_dashboard_portrait(snap)


def _render_dashboard_portrait(snap: MacSnapshot) -> Image.Image:
    W, H = PORTRAIT_W, PORTRAIT_H  # 552 x 768
    img = Image.new("RGB", (W, H), RGB_WHITE)
    draw = ImageDraw.Draw(img)

    M = 18  # outer margin
    G = 12  # grid gutter

    # Fonts
    f_clock = load_font(58, bold=True, mono=True)
    f_host = load_font(21, bold=True)
    f_sub = load_font(15, bold=False)
    f_tag = load_font(14, bold=True)
    f_big = load_font(42, bold=True, mono=True)
    f_unit = load_font(18, bold=True, mono=True)
    f_body = load_font(16, bold=False)
    f_body_b = load_font(16, bold=True)
    f_mono = load_font(15, bold=False, mono=True)
    f_mono_b = load_font(15, bold=True, mono=True)
    f_small = load_font(13, bold=False)

    # ── 1. HEADER BANNER (Black card with Yellow/White high contrast) ─────────
    hdr_y0, hdr_y1 = M, M + 110
    _draw_card(draw, (M, hdr_y0, W - M, hdr_y1), fill=RGB_BLACK, outline=RGB_BLACK, radius=16)

    # Left side: Host + Chip + Date
    wd = WEEKDAY_ZH[snap.timestamp.weekday()]
    date_str = snap.timestamp.strftime("%Y-%m-%d") + f" · {wd}"
    host_disp = _truncate(draw, snap.hostname, f_host, 276)
    chip_disp = _truncate(draw, snap.subtitle or snap.chip, f_sub, 276)

    # Accent dot + hostname
    dot_col = RGB_RED if (snap.has_battery and (snap.battery_pct or 100) <= 20) else RGB_YELLOW
    draw.ellipse((M + 16, hdr_y0 + 20, M + 28, hdr_y0 + 32), fill=dot_col)
    _draw_sharp_text(img, (M + 36, hdr_y0 + 15), host_disp, f_host, RGB_WHITE, anchor="lt")
    _draw_sharp_text(img, (M + 16, hdr_y0 + 47), chip_disp, f_sub, RGB_YELLOW, anchor="lt")
    _draw_sharp_text(img, (M + 16, hdr_y0 + 76), date_str, f_body, RGB_WHITE, anchor="lt")

    # Right side: Large crisp clock
    time_str = snap.timestamp.strftime("%H:%M")
    _draw_sharp_text(img, (W - M - 16, hdr_y0 + 52), time_str, f_clock, RGB_WHITE, anchor="rm")
    # Thin yellow underline under clock
    draw.rectangle((W - M - 196, hdr_y1 - 16, W - M - 16, hdr_y1 - 11), fill=RGB_YELLOW)

    # ── 2. 2×2 SYSTEM METRICS GRID ───────────────────────────────────────────
    card_w = (W - 2 * M - G) // 2
    card_h = 132
    row1_y = hdr_y1 + G
    row2_y = row1_y + card_h + G
    col1_x = M
    col2_x = M + card_w + G

    # Card 1: CPU
    cpu_bg = RGB_YELLOW if snap.cpu_pct >= 60 and snap.cpu_pct < 85 else RGB_WHITE
    _draw_card(draw, (col1_x, row1_y, col1_x + card_w, row1_y + card_h), fill=cpu_bg)
    _draw_badge(img, draw, col1_x + 12, row1_y + 10, "CPU", RGB_BLACK, RGB_WHITE, f_tag, pad_x=8, pad_y=3)
    _draw_sharp_text(img, (col1_x + card_w - 12, row1_y + 15), f"{snap.cpu_cores} 核", f_small, RGB_BLACK, anchor="rt")
    _draw_sharp_text(
        img, (col1_x + 12, row1_y + 40), f"{snap.cpu_pct:.0f}%", f_big,
        RGB_RED if snap.cpu_pct >= 85 else RGB_BLACK, anchor="lt"
    )
    _draw_segmented_bar(
        draw, col1_x + 12, row1_y + 90, card_w - 24, 12, snap.cpu_pct,
        fill_color=RGB_RED if snap.cpu_pct >= 85 else RGB_BLACK, segments=10,
    )
    _draw_sharp_text(
        img, (col1_x + 12, row1_y + 109),
        f"负载 {snap.load_1m:.2f} / {snap.load_5m:.2f}",
        f_small, RGB_BLACK, anchor="lt",
    )

    # Card 2: MEMORY
    mem_high = snap.mem_pct >= 85
    mem_warn = 70 <= snap.mem_pct < 85
    mem_bg = RGB_YELLOW if mem_warn else RGB_WHITE
    _draw_card(draw, (col2_x, row1_y, col2_x + card_w, row1_y + card_h), fill=mem_bg)
    _draw_badge(
        img, draw, col2_x + 12, row1_y + 10, "内存 MEM",
        RGB_RED if mem_high else RGB_BLACK, RGB_WHITE, f_tag, pad_x=8, pad_y=3,
    )
    if snap.swap_used_gb >= 0.5:
        _draw_sharp_text(
            img, (col2_x + card_w - 12, row1_y + 15),
            f"SW {snap.swap_used_gb:.1f}G", f_small, RGB_RED if snap.swap_used_gb >= 4 else RGB_BLACK, anchor="rt"
        )
    _draw_sharp_text(
        img, (col2_x + 12, row1_y + 40), f"{snap.mem_pct:.0f}%", f_big,
        RGB_RED if mem_high else RGB_BLACK, anchor="lt",
    )
    _draw_segmented_bar(
        draw, col2_x + 12, row1_y + 90, card_w - 24, 12, snap.mem_pct,
        fill_color=RGB_RED if mem_high else RGB_BLACK, segments=10,
    )
    _draw_sharp_text(
        img, (col2_x + 12, row1_y + 109),
        f"{snap.mem_used_gb:.1f} / {snap.mem_total_gb:.0f} GB",
        f_small, RGB_BLACK, anchor="lt",
    )

    # Card 3: DISK
    disk_crit = snap.disk_pct >= 85
    _draw_card(draw, (col1_x, row2_y, col1_x + card_w, row2_y + card_h), fill=RGB_WHITE)
    _draw_badge(
        img, draw, col1_x + 12, row2_y + 10, "磁盘 DISK",
        RGB_RED if disk_crit else RGB_BLACK, RGB_WHITE, f_tag, pad_x=8, pad_y=3,
    )
    _draw_sharp_text(
        img, (col1_x + card_w - 12, row2_y + 15),
        f"余 {snap.disk_free_gb:.0f}G", f_small, RGB_RED if snap.disk_free_gb < 20 else RGB_BLACK, anchor="rt",
    )
    _draw_sharp_text(
        img, (col1_x + 12, row2_y + 40), f"{snap.disk_pct:.0f}%", f_big,
        RGB_RED if disk_crit else RGB_BLACK, anchor="lt",
    )
    _draw_segmented_bar(
        draw, col1_x + 12, row2_y + 90, card_w - 24, 12, snap.disk_pct,
        fill_color=RGB_RED if disk_crit else (RGB_YELLOW if snap.disk_pct >= 70 else RGB_BLACK),
        segments=10,
    )
    _draw_sharp_text(
        img, (col1_x + 12, row2_y + 109),
        f"{snap.disk_used_gb:.0f} / {snap.disk_total_gb:.0f} GB",
        f_small, RGB_BLACK, anchor="lt",
    )

    # Card 4: BATTERY (MacBook) OR NETWORK/POWER (Desktop Mac)
    if snap.has_battery and snap.battery_pct is not None:
        bp = snap.battery_pct
        bat_low = bp <= 20 and not snap.battery_plugged
        bat_bg = RGB_YELLOW if snap.battery_plugged and bp < 99 else RGB_WHITE
        _draw_card(draw, (col2_x, row2_y, col2_x + card_w, row2_y + card_h), fill=bat_bg)
        _draw_badge(
            img, draw, col2_x + 12, row2_y + 10, "电量 BAT",
            RGB_RED if bat_low else RGB_BLACK, RGB_WHITE, f_tag, pad_x=8, pad_y=3,
        )
        _draw_sharp_text(img, (col2_x + card_w - 12, row2_y + 15), snap.power_label, f_small, RGB_BLACK, anchor="rt")
        _draw_sharp_text(
            img, (col2_x + 12, row2_y + 40), f"{bp}%", f_big,
            RGB_RED if bat_low else RGB_BLACK, anchor="lt",
        )
        _draw_segmented_bar(
            draw, col2_x + 12, row2_y + 90, card_w - 24, 12, float(bp),
            fill_color=RGB_RED if bat_low else RGB_BLACK, segments=10,
        )
        _draw_sharp_text(
            img, (col2_x + 12, row2_y + 109),
            f"IP {snap.net_ip}", f_small, RGB_BLACK, anchor="lt",
        )
    else:
        # Desktop Mac (AC Power): show live Network card!
        _draw_card(draw, (col2_x, row2_y, col2_x + card_w, row2_y + card_h), fill=RGB_WHITE)
        _draw_badge(img, draw, col2_x + 12, row2_y + 10, "网络 NET", RGB_BLACK, RGB_WHITE, f_tag, pad_x=8, pad_y=3)
        _draw_sharp_text(
            img, (col2_x + card_w - 12, row2_y + 15),
            snap.net_iface or "AC", f_small, RGB_BLACK, anchor="rt",
        )
        rx_s = format_rate(snap.net_rx_bps)
        tx_s = format_rate(snap.net_tx_bps)
        _draw_sharp_text(img, (col2_x + 12, row2_y + 44), f"↓ {rx_s}", f_unit, RGB_BLACK, anchor="lt")
        _draw_sharp_text(img, (col2_x + 12, row2_y + 72), f"↑ {tx_s}", f_unit, RGB_RED if snap.net_tx_bps > 1e6 else RGB_BLACK, anchor="lt")
        draw.line((col2_x + 12, row2_y + 101, col2_x + card_w - 12, row2_y + 101), fill=RGB_BLACK, width=1)
        _draw_sharp_text(
            img, (col2_x + 12, row2_y + 109),
            _truncate(draw, f"IP {snap.net_ip}", f_small, card_w - 24),
            f_small, RGB_BLACK, anchor="lt",
        )

    # ── 3. ACTIVE CONTEXT STRIP (Yellow accent strip) ────────────────────────
    ctx_y0 = row2_y + card_h + G
    ctx_y1 = ctx_y0 + 46
    _draw_card(draw, (M, ctx_y0, W - M, ctx_y1), fill=RGB_YELLOW, outline=RGB_BLACK, radius=12)

    app_label = snap.front_app or "桌面 / 待机"
    bw = _draw_badge(img, draw, M + 12, ctx_y0 + 10, "前台应用", RGB_BLACK, RGB_WHITE, f_small, pad_x=8, pad_y=3)
    app_x = M + 12 + bw + 10
    up_str = f"运行 {format_uptime(snap.uptime_s)}"
    up_w = _text_w(draw, up_str, f_small)
    avail_app_w = (W - M - 14 - up_w - 12) - app_x
    _draw_sharp_text(
        img, (app_x, ctx_y0 + 23),
        _truncate(draw, app_label, f_body_b, max(60, avail_app_w)),
        f_body_b, RGB_BLACK, anchor="lm",
    )
    _draw_sharp_text(img, (W - M - 14, ctx_y0 + 23), up_str, f_small, RGB_BLACK, anchor="rm")

    # ── 4. LOWER EXTENSIBLE PANEL (Custom Widgets / Notes OR Top Processes) ──
    low_y0 = ctx_y1 + G
    foot_h = 30
    low_y1 = H - M - foot_h - 8
    _draw_card(draw, (M, low_y0, W - M, low_y1), fill=RGB_WHITE, outline=RGB_BLACK, radius=14)

    if snap.widgets or snap.notes:
        _render_custom_section(img, draw, snap, M, low_y0, W - M, low_y1, f_tag, f_body_b, f_body, f_mono_b, f_small)
    else:
        _render_processes_section(img, draw, snap, M, low_y0, W - M, low_y1, f_tag, f_body_b, f_mono, f_mono_b, f_small)

    # ── 5. FOOTER STRIP ──────────────────────────────────────────────────────
    fy = H - M - 12
    draw.line((M, fy - 18, W - M, fy - 18), fill=RGB_BLACK, width=2)
    foot_l = f"MOINK USB · {snap.power_label}"
    if snap.has_battery:
        foot_l += f" · ↓{format_rate(snap.net_rx_bps)}"
    _draw_sharp_text(img, (M, fy), foot_l, f_small, RGB_BLACK, anchor="lm")

    # 4-color registration marks on bottom right (Black / White / Yellow / Red)
    sq = 12
    gap_sq = 5
    rx = W - M - (sq * 4 + gap_sq * 3)
    for idx, col in enumerate((RGB_BLACK, RGB_WHITE, RGB_YELLOW, RGB_RED)):
        sx = rx + idx * (sq + gap_sq)
        draw.rectangle((sx, fy - sq // 2, sx + sq, fy + sq // 2), fill=col, outline=RGB_BLACK, width=1)

    return img


def _render_processes_section(
    img: Image.Image,
    draw: ImageDraw.ImageDraw,
    snap: MacSnapshot,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    f_tag,
    f_body_b,
    f_mono,
    f_mono_b,
    f_small,
) -> None:
    """Default lower panel: Top active Mac processes (easily replaced by custom widgets)."""
    _draw_badge(img, draw, x0 + 14, y0 + 12, "活跃进程 · TOP", RGB_BLACK, RGB_WHITE, f_tag, pad_x=9, pad_y=3)
    _draw_sharp_text(img, (x1 - 14, y0 + 17), "CPU / 内存", f_small, RGB_BLACK, anchor="rt")
    draw.line((x0 + 14, y0 + 46, x1 - 14, y0 + 46), fill=RGB_BLACK, width=1)

    if not snap.top_procs:
        _draw_sharp_text(img, ((x0 + x1) // 2, (y0 + y1) // 2 + 12), "暂无活跃进程数据", f_body_b, RGB_BLACK, anchor="mm")
        return

    avail_h = (y1 - 10) - (y0 + 52)
    min_row_h = 32
    max_rows = max(1, min(4, avail_h // min_row_h))
    rows = snap.top_procs[:max_rows]
    row_h = min(44, max(min_row_h, avail_h // max(1, len(rows))))

    for i, proc in enumerate(rows):
        ry = y0 + 54 + i * row_h
        if ry + 26 > y1 - 6:
            break
        if i > 0:
            # Subtle dashed divider
            for dx in range(x0 + 16, x1 - 16, 8):
                draw.line((dx, ry - 4, min(dx + 3, x1 - 16), ry - 4), fill=RGB_BLACK, width=1)

        # Rank pill
        pill_bg = RGB_RED if (i == 0 and proc.cpu_pct >= 50) else (RGB_YELLOW if i == 0 else RGB_WHITE)
        pill_fg = RGB_WHITE if pill_bg == RGB_RED else RGB_BLACK
        draw.rounded_rectangle((x0 + 14, ry + 4, x0 + 36, ry + 26), radius=5, fill=pill_bg, outline=RGB_BLACK, width=1)
        _draw_sharp_text(img, (x0 + 25, ry + 15), str(i + 1), f_small, pill_fg, anchor="mm")

        mem_str = f"{proc.mem_mb / 1024:.1f}G" if proc.mem_mb >= 1024 else f"{proc.mem_mb:.0f}M"
        cpu_str = f"{proc.cpu_pct:4.0f}%"
        stat_str = f"{cpu_str} · {mem_str:>5}"
        stat_w = _text_w(draw, stat_str, f_mono_b)

        name_max_w = (x1 - 16 - stat_w - 12) - (x0 + 46)
        _draw_sharp_text(
            img, (x0 + 46, ry + 15),
            _truncate(draw, proc.name, f_body_b, max(80, name_max_w)),
            f_body_b, RGB_BLACK, anchor="lm",
        )
        _draw_sharp_text(
            img, (x1 - 16, ry + 15), stat_str, f_mono_b,
            RGB_RED if proc.cpu_pct >= 80 else RGB_BLACK, anchor="rm",
        )


def _render_custom_section(
    img: Image.Image,
    draw: ImageDraw.ImageDraw,
    snap: MacSnapshot,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    f_tag,
    f_body_b,
    f_body,
    f_mono_b,
    f_small,
) -> None:
    """Extensible lower panel for user-injected app widgets & notes."""
    _draw_badge(img, draw, x0 + 14, y0 + 12, "应用与信息", RGB_RED, RGB_WHITE, f_tag, pad_x=9, pad_y=3)
    draw.line((x0 + 14, y0 + 46, x1 - 14, y0 + 46), fill=RGB_BLACK, width=1)

    cur_y = y0 + 49
    inner_w = (x1 - x0) - 28
    avail_h = (y1 - 8) - cur_y
    notes_reserve = min(len(snap.notes), 2) * 23 if snap.notes else 0

    if snap.widgets:
        widgets = snap.widgets[:4]
        cols = 2 if len(widgets) >= 2 else 1
        rows_n = (len(widgets) + cols - 1) // cols
        cell_w = (inner_w - (10 if cols == 2 else 0)) // cols
        gap_y = 6
        max_cell_h = (avail_h - notes_reserve - gap_y * (rows_n - 1)) // rows_n
        if max_cell_h < 54 and notes_reserve > 0:
            max_cell_h = (avail_h - gap_y * (rows_n - 1)) // rows_n
        cell_h = min(84, max(54, max_cell_h))
        for idx, w in enumerate(widgets):
            r, c = divmod(idx, cols)
            cx0 = x0 + 14 + c * (cell_w + 10)
            cy0 = cur_y + r * (cell_h + gap_y)
            if cy0 + cell_h > y1 - 6:
                break
            acc = _accent_name_to_rgb(w.accent)
            bg = RGB_YELLOW if acc == RGB_YELLOW else RGB_WHITE
            _draw_card(draw, (cx0, cy0, cx0 + cell_w, cy0 + cell_h), fill=bg, outline=RGB_BLACK, radius=10, width=2)
            # Left accent bar
            draw.rectangle((cx0 + 2, cy0 + 8, cx0 + 7, cy0 + cell_h - 8), fill=acc)
            if cell_h >= 66:
                _draw_sharp_text(
                    img, (cx0 + 14, cy0 + 6),
                    _truncate(draw, w.title, f_small, cell_w - 22), f_small, RGB_BLACK, anchor="lt",
                )
                _draw_sharp_text(
                    img, (cx0 + 14, cy0 + 24),
                    _truncate(draw, w.value, f_body_b, cell_w - 22),
                    f_body_b, RGB_RED if acc == RGB_RED else RGB_BLACK, anchor="lt",
                )
                if w.sub:
                    _draw_sharp_text(
                        img, (cx0 + 14, cy0 + cell_h - 6),
                        _truncate(draw, w.sub, f_small, cell_w - 22), f_small, RGB_BLACK, anchor="lb",
                    )
            else:
                # Compact 2-line card when 4 widgets + note share the box
                _draw_sharp_text(
                    img, (cx0 + 14, cy0 + 7),
                    _truncate(draw, w.title, f_small, cell_w - 22), f_small, RGB_BLACK, anchor="lt",
                )
                _draw_sharp_text(
                    img, (cx0 + 14, cy0 + cell_h - 8),
                    _truncate(draw, w.value, f_body_b, cell_w - 22),
                    f_body_b, RGB_RED if acc == RGB_RED else RGB_BLACK, anchor="lb",
                )
        cur_y += rows_n * (cell_h + gap_y) + 2

    for note in snap.notes:
        if cur_y + 18 > y1 - 4:
            break
        draw.rectangle((x0 + 16, cur_y + 5, x0 + 22, cur_y + 13), fill=RGB_RED)
        _draw_sharp_text(
            img, (x0 + 30, cur_y + 9),
            _truncate(draw, note, f_small, inner_w - 22),
            f_small, RGB_BLACK, anchor="lm",
        )
        cur_y += 22


def _render_dashboard_landscape(snap: MacSnapshot) -> Image.Image:
    """Landscape 768x552 dashboard variant."""
    W, H = DEV_W, DEV_H  # 768 x 552
    img = Image.new("RGB", (W, H), RGB_WHITE)
    draw = ImageDraw.Draw(img)

    M = 20
    G = 14
    f_clock = load_font(56, bold=True, mono=True)
    f_host = load_font(22, bold=True)
    f_sub = load_font(16, bold=False)
    f_tag = load_font(15, bold=True)
    f_big = load_font(40, bold=True, mono=True)
    f_body = load_font(17, bold=False)
    f_body_b = load_font(17, bold=True)
    f_mono = load_font(16, bold=False, mono=True)
    f_mono_b = load_font(16, bold=True, mono=True)
    f_small = load_font(14, bold=False)

    # Top header (full width)
    hdr_y1 = M + 96
    _draw_card(draw, (M, M, W - M, hdr_y1), fill=RGB_BLACK, outline=RGB_BLACK, radius=16)
    wd = WEEKDAY_ZH[snap.timestamp.weekday()]
    date_str = snap.timestamp.strftime("%Y-%m-%d") + f" · {wd}"
    _draw_sharp_text(img, (M + 20, M + 18), f"{snap.hostname}  |  {snap.subtitle or snap.chip}", f_host, RGB_WHITE, anchor="lt")
    _draw_sharp_text(img, (M + 20, M + 54), f"{date_str}   ·   运行 {format_uptime(snap.uptime_s)}   ·   前台: {snap.front_app or '桌面'}", f_sub, RGB_YELLOW, anchor="lt")
    _draw_sharp_text(img, (W - M - 20, M + 48), snap.timestamp.strftime("%H:%M"), f_clock, RGB_WHITE, anchor="rm")

    # 3 metric cards across top row
    row_y0 = hdr_y1 + G
    row_h = 144
    cw3 = (W - 2 * M - 2 * G) // 3
    metrics = [
        ("CPU", f"{snap.cpu_pct:.0f}%", snap.cpu_pct, f"负载 {snap.load_1m:.2f} · {snap.cpu_cores}核", 60, 85),
        ("内存 MEM", f"{snap.mem_pct:.0f}%", snap.mem_pct, f"{snap.mem_used_gb:.1f}/{snap.mem_total_gb:.0f} GB", 70, 85),
        ("磁盘 DISK", f"{snap.disk_pct:.0f}%", snap.disk_pct, f"剩余 {snap.disk_free_gb:.0f} GB", 70, 85),
    ]
    for i, (label, val, pct, sub, w_th, c_th) in enumerate(metrics):
        cx = M + i * (cw3 + G)
        bg = RGB_YELLOW if w_th <= pct < c_th else RGB_WHITE
        _draw_card(draw, (cx, row_y0, cx + cw3, row_y0 + row_h), fill=bg)
        _draw_badge(img, draw, cx + 12, row_y0 + 12, label, RGB_RED if pct >= c_th else RGB_BLACK, RGB_WHITE, f_tag, pad_x=8, pad_y=3)
        _draw_sharp_text(img, (cx + 14, row_y0 + 48), val, f_big, RGB_RED if pct >= c_th else RGB_BLACK, anchor="lt")
        _draw_segmented_bar(draw, cx + 14, row_y0 + 98, cw3 - 28, 12, pct, RGB_RED if pct >= c_th else RGB_BLACK, segments=10)
        _draw_sharp_text(img, (cx + 14, row_y0 + 118), sub, f_small, RGB_BLACK, anchor="lt")

    # Bottom row: Left = Network/Power card, Right = Processes / Custom Widgets
    bot_y0 = row_y0 + row_h + G
    bot_y1 = H - M
    left_w = 240
    _draw_card(draw, (M, bot_y0, M + left_w, bot_y1), fill=RGB_WHITE)
    _draw_badge(img, draw, M + 14, bot_y0 + 12, "网络与电源", RGB_BLACK, RGB_WHITE, f_tag, pad_x=8, pad_y=3)
    pwr = f"{snap.battery_pct}% ({snap.power_label})" if (snap.has_battery and snap.battery_pct is not None) else snap.power_label
    _draw_sharp_text(img, (M + 14, bot_y0 + 52), pwr, f_body_b, RGB_BLACK, anchor="lt")
    _draw_sharp_text(img, (M + 14, bot_y0 + 88), f"↓ {format_rate(snap.net_rx_bps)}", f_mono_b, RGB_BLACK, anchor="lt")
    _draw_sharp_text(img, (M + 14, bot_y0 + 116), f"↑ {format_rate(snap.net_tx_bps)}", f_mono_b, RGB_BLACK, anchor="lt")
    _draw_sharp_text(img, (M + 14, bot_y0 + 152), f"IP {snap.net_ip}", f_small, RGB_BLACK, anchor="lt")
    _draw_sharp_text(img, (M + 14, bot_y1 - 24), "MOINK · USB", f_small, RGB_RED, anchor="lt")

    rx0 = M + left_w + G
    _draw_card(draw, (rx0, bot_y0, W - M, bot_y1), fill=RGB_WHITE)
    if snap.widgets or snap.notes:
        _render_custom_section(img, draw, snap, rx0, bot_y0, W - M, bot_y1, f_tag, f_body_b, f_body, f_mono_b, f_small)
    else:
        _render_processes_section(img, draw, snap, rx0, bot_y0, W - M, bot_y1, f_tag, f_body_b, f_mono, f_mono_b, f_small)
    return img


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
