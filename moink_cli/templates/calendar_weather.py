"""Plan A big-font portrait (552x768) Calendar & Weather template for 3.98" e-ink.

Minimum font size is 20px (~2.1mm on a 3.98" panel) for comfortable 50-70cm
desk legibility, using strictly 4 BWRY colors with zero gray anti-aliasing.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List

from PIL import Image

from ..palette import RGB_BLACK, RGB_RED, RGB_WHITE, RGB_YELLOW
from ..ui_kit import (
    draw_card,
    draw_clean_header,
    draw_pill,
    draw_sharp_text,
    draw_weather_icon,
    get_cjk_font,
    get_num_font,
    new_portrait_canvas,
    text_size,
    truncate_text,
)


def render_calendar_weather_page(
    data: Dict[str, Any],
    *,
    options: Dict[str, Any] | None = None,
) -> Image.Image:
    """Render 552x768 big-font Calendar + Live Weather + 3-Day Forecast + Tip."""
    opts = options or {}
    cal = data.get("calendar") if isinstance(data.get("calendar"), dict) else {}
    wx = data.get("weather") if isinstance(data.get("weather"), dict) else {}

    img, draw = new_portrait_canvas()
    W = img.width
    M = 18

    now = datetime.now()
    year = int(cal.get("year") or now.year)
    month = int(cal.get("month") or now.month)
    day = int(cal.get("day") or now.day)
    weekday = str(cal.get("weekday") or "")
    lunar = str(cal.get("lunar") or "")
    holiday_note = str(cal.get("holiday_note") or "")
    updated_at = str(data.get("updated_at") or wx.get("fetched_at") or now.strftime("%H:%M"))

    draw_clean_header(img, draw, title=f"{year} 年 {month} 月", updated_at=updated_at, margin=M)

    f_20 = get_cjk_font(20, "medium")
    f_20_b = get_cjk_font(20, "semibold")
    f_22_b = get_cjk_font(22, "semibold")
    f_24_b = get_cjk_font(24, "semibold")
    f_26_b = get_cjk_font(26, "semibold")
    f_fc_temp = get_num_font(34)
    f_temp_hero = get_num_font(82)
    f_day_hero = get_num_font(148)

    # ── 1. HERO SPLIT (y = 82 .. 346, h = 264) ───────────────────────────────
    hero_y0, hero_y1 = 82, 346
    left_x0, left_x1 = M, 248  # w = 230
    right_x0, right_x1 = 262, W - M  # w = 272

    # Left: Iconic Yellow Date Card
    draw_card(draw, (left_x0, hero_y0, left_x1, hero_y1), fill=RGB_YELLOW, outline=RGB_BLACK, radius=18, width=2)
    if lunar:
        draw_sharp_text(
            img, (left_x0 + 16, hero_y0 + 30),
            truncate_text(draw, lunar, f_22_b, 126),
            f_22_b, RGB_BLACK, anchor="lm",
        )
    if weekday:
        draw_pill(
            img, draw, left_x1 - 14, hero_y0 + 30, weekday, f_22_b,
            bg=RGB_RED, fg=RGB_WHITE, pad_x=11, pad_y=4, radius=8, align="right",
        )
    draw_sharp_text(
        img, ((left_x0 + left_x1) // 2, hero_y0 + 134), str(day), f_day_hero, RGB_BLACK, anchor="mm"
    )
    draw.line((left_x0 + 16, hero_y1 - 52, left_x1 - 16, hero_y1 - 52), fill=RGB_BLACK, width=2)
    if holiday_note:
        draw.ellipse((left_x0 + 18, hero_y1 - 31, left_x0 + 28, hero_y1 - 21), fill=RGB_RED)
        draw_sharp_text(
            img, (left_x0 + 36, hero_y1 - 26),
            truncate_text(draw, holiday_note, f_22_b, (left_x1 - left_x0) - 48),
            f_22_b, RGB_BLACK, anchor="lm",
        )

    # Right: Live Weather Card
    draw_card(draw, (right_x0, hero_y0, right_x1, hero_y1), fill=RGB_WHITE, outline=RGB_BLACK, radius=18, width=2)
    city = str(wx.get("city") or opts.get("city") or "本地")
    cond = str(wx.get("condition") or "--")
    icon = str(wx.get("icon") or "cloudy")
    aqi = wx.get("aqi")
    aqi_cat = str(wx.get("aqi_category") or "")

    has_aqi = aqi is not None
    aqi_reserve = 0
    if has_aqi:
        aqi_val = int(aqi)
        aqi_bg = RGB_RED if aqi_val > 150 else RGB_YELLOW
        aqi_fg = RGB_WHITE if aqi_val > 150 else RGB_BLACK
        aqi_txt = f"{aqi_cat} {aqi_val}".strip()
        aqi_pw, _ = draw_pill(
            img, draw, right_x1 - 14, hero_y0 + 30, aqi_txt, f_20_b,
            bg=aqi_bg, fg=aqi_fg,
            outline=None if aqi_bg == RGB_RED else RGB_BLACK,
            pad_x=9, pad_y=3, radius=7, align="right",
        )
        aqi_reserve = aqi_pw + 8
    city_max_w = max(80, (right_x1 - 14 - aqi_reserve) - (right_x0 + 16))
    draw_sharp_text(
        img, (right_x0 + 16, hero_y0 + 30),
        truncate_text(draw, f"{city} · {cond}", f_22_b, city_max_w),
        f_22_b, RGB_BLACK, anchor="lm",
    )

    draw_weather_icon(draw, icon, right_x0 + 66, hero_y0 + 124, size=92)
    temp_val = wx.get("temp")
    temp_str = f"{int(round(float(temp_val)))}°" if temp_val is not None else "--°"
    draw_sharp_text(img, (right_x1 - 14, hero_y0 + 114), temp_str, f_temp_hero, RGB_BLACK, anchor="rm")
    feels_val = wx.get("feels_like")
    feels_str = f"体感 {int(round(float(feels_val)))}°C" if feels_val is not None else "暂无实况"
    draw_sharp_text(img, (right_x1 - 16, hero_y0 + 170), feels_str, f_20, RGB_BLACK, anchor="rm")

    # Bottom 2 roomy metrics: Humidity | Wind
    w_div_y = hero_y1 - 52
    draw.line((right_x0 + 14, w_div_y, right_x1 - 14, w_div_y), fill=RGB_BLACK, width=2)
    mid_wx = (right_x0 + right_x1) // 2
    draw.line((mid_wx, w_div_y + 10, mid_wx, hero_y1 - 10), fill=RGB_BLACK, width=2)
    stat_cy = (w_div_y + hero_y1) // 2
    hum = wx.get("humidity")
    hum_str = f"湿度 {int(hum)}%" if hum is not None else "湿度 --"
    wind_str = str(wx.get("wind") or "--")
    draw_sharp_text(
        img, ((right_x0 + mid_wx) // 2, stat_cy),
        truncate_text(draw, hum_str, f_20_b, (mid_wx - right_x0) - 10),
        f_20_b, RGB_BLACK, anchor="mm",
    )
    draw_sharp_text(
        img, ((mid_wx + right_x1) // 2, stat_cy),
        truncate_text(draw, wind_str, f_20_b, (right_x1 - mid_wx) - 10),
        f_20_b, RGB_BLACK, anchor="mm",
    )

    # ── 2. 3-DAY HORIZONTAL FORECAST ROWS (y = 362 .. 666) ───────────────────
    fc_y0 = 362
    fc_gap = 14
    fc_h = 92
    raw_fc = wx.get("forecast") if isinstance(wx.get("forecast"), list) else []
    fc_rows: List[Dict[str, Any]] = [r for r in raw_fc[:3] if isinstance(r, dict)]
    while len(fc_rows) < 3:
        idx = len(fc_rows)
        fc_rows.append(
            {
                "day_label": ("今天", "明天", "后天")[idx],
                "weekday": "",
                "icon": "cloudy",
                "condition": "--",
                "temp_min": None,
                "temp_max": None,
                "alert": False,
            }
        )

    for i, row in enumerate(fc_rows):
        ry0 = fc_y0 + i * (fc_h + fc_gap)
        ry1 = ry0 + fc_h
        rcy = (ry0 + ry1) // 2
        is_alert = bool(row.get("alert", False))
        draw_card(
            draw, (M, ry0, W - M, ry1),
            fill=RGB_WHITE, outline=RGB_RED if is_alert else RGB_BLACK, radius=16, width=2,
        )
        fg = RGB_RED if is_alert else RGB_BLACK
        day_lbl = str(row.get("day_label") or "")
        wd_lbl = str(row.get("weekday") or "")
        left_txt = f"{day_lbl} {wd_lbl}".strip()
        draw_sharp_text(img, (M + 20, rcy), truncate_text(draw, left_txt, f_26_b, 148), f_26_b, fg, anchor="lm")

        draw_weather_icon(draw, str(row.get("icon") or "cloudy"), M + 206, rcy, size=58)
        tmin = row.get("temp_min")
        tmax = row.get("temp_max")
        trange = f"{int(tmin)}° ~ {int(tmax)}°" if (tmin is not None and tmax is not None) else "--°"
        trange_w, _ = text_size(draw, trange, f_fc_temp)
        cond_max_w = max(56, (W - M - 20 - trange_w - 8) - (M + 256))
        cond_txt = str(row.get("condition") or "--")
        draw_sharp_text(img, (M + 256, rcy), truncate_text(draw, cond_txt, f_26_b, cond_max_w), f_26_b, fg, anchor="lm")
        draw_sharp_text(
            img, (W - M - 20, rcy + 1), trange, f_fc_temp,
            RGB_RED if is_alert else RGB_BLACK, anchor="rm",
        )

    # ── 3. BIG-FONT TIP BANNER (y = 682 .. 750) ──────────────────────────────
    tip_y0, tip_y1 = 682, 750
    tip_cy = (tip_y0 + tip_y1) // 2
    tip_txt = str(opts.get("tip_override") or wx.get("tip") or "天气舒适 · 适宜通勤出行")
    draw_card(draw, (M, tip_y0, W - M, tip_y1), fill=RGB_YELLOW, outline=RGB_BLACK, radius=14, width=2)
    bw, _ = draw_pill(
        img, draw, M + 14, tip_cy, "提示", f_22_b,
        bg=RGB_BLACK, fg=RGB_WHITE, pad_x=12, pad_y=5, radius=8,
    )
    max_tip_w = (W - M - 14) - (M + 26 + bw)
    draw_sharp_text(
        img, (M + 26 + bw, tip_cy),
        truncate_text(draw, tip_txt, f_24_b, max(120, max_tip_w)),
        f_24_b, RGB_BLACK, anchor="lm",
    )

    return img
