"""Big-font portrait (552x768) AI Account Quotas template for 3.98" e-ink.

Features:
  - Clean minimalist header (no account count, no summary strip, no footer chrome)
  - Subscription Plan badge next to each account name (e.g. PRO / PLUS / 企业版)
  - Uniform window rows (`5h` / `周` / `月`) with solid continuous progress bars
    and elapsed-time markers (`▼` + tick)
  - Pace-based 3-color coding (`pace = used_pct / time_pct`):
      < yellow_min  -> Black
      yellow_min..red_above -> Yellow (default 0.8x - 1.2x)
      > red_above   -> Red
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Tuple

from PIL import Image

from ..palette import RGB_BLACK, RGB_RED, RGB_WHITE, RGB_YELLOW
from ..ui_kit import (
    draw_card,
    draw_clean_header,
    draw_pill,
    draw_sharp_text,
    draw_solid_progress_bar,
    get_cjk_font,
    get_num_font,
    new_portrait_canvas,
    text_size,
    truncate_text,
)


def pace_to_color(
    pace: float,
    *,
    yellow_min: float = 0.8,
    red_above: float = 1.2,
) -> Tuple[int, int, int]:
    """Map burn rate (used_pct / time_pct) to 4-color BWRY bar color."""
    if pace > red_above:
        return RGB_RED
    if pace >= yellow_min:
        return RGB_YELLOW
    return RGB_BLACK


def render_ai_quota_page(
    data: Dict[str, Any],
    *,
    options: Dict[str, Any] | None = None,
) -> Image.Image:
    """Render 552x768 big-font AI Account Quotas page (gracefully adapts for 1..4 accounts)."""
    opts = options or {}
    yellow_min = float(opts.get("yellow_min", 0.8))
    red_above = float(opts.get("red_above", 1.2))
    title = str(opts.get("title") or "AI 账户额度")

    img, draw = new_portrait_canvas()
    W = img.width
    M = 18

    updated_at = str(data.get("updated_at") or datetime.now().strftime("%H:%M"))
    draw_clean_header(img, draw, title=title, updated_at=updated_at, margin=M)

    raw_accounts = data.get("accounts") if isinstance(data.get("accounts"), list) else []
    accounts: List[Dict[str, Any]] = [a for a in raw_accounts if isinstance(a, dict)][:4]

    if not accounts:
        draw_card(draw, (M, 86, W - M, 280), fill=RGB_WHITE, outline=RGB_BLACK, radius=16, width=2)
        draw_sharp_text(
            img, (W // 2, 165), "暂无可用 AI 额度数据",
            get_cjk_font(26, "semibold"), RGB_BLACK, anchor="mm",
        )
        draw_sharp_text(
            img, (W // 2, 212), "请检查 agy / codex 登录或扩展配置",
            get_cjk_font(20, "regular"), RGB_BLACK, anchor="mm",
        )
        return img

    n_cards = len(accounts)
    compact = n_cards >= 4

    # Typography scales cleanly for 1-3 accounts (primary big-font design) vs 4 accounts
    f_acc_name = get_cjk_font(23 if compact else 28, "semibold")
    f_plan = get_cjk_font(16 if compact else 19, "semibold")
    f_win_tag = get_cjk_font(17 if compact else 20, "semibold")
    f_pct = get_num_font(28 if compact else 36)
    f_meta = get_cjk_font(17 if compact else 21, "regular")
    f_meta_b = get_cjk_font(17 if compact else 21, "medium")

    y_start = 82
    y_end = 750
    card_gap = 12 if compact else 16
    avail_h = y_end - y_start - card_gap * (n_cards - 1)
    # Keep proportional height when only 1-2 accounts are active instead of over-stretching
    max_card_h = 228 if n_cards <= 2 else 212
    card_h = min(max_card_h, avail_h // n_cards)

    lx = M + 16
    rx = W - M - 16
    win_tag_w = 46 if compact else 54
    bar_x0 = lx + win_tag_w + 12
    pct_col_w = 60 if compact else 74
    bar_x1 = rx - pct_col_w - 10
    bar_w = bar_x1 - bar_x0

    for idx, acc in enumerate(accounts):
        y0 = y_start + idx * (card_h + card_gap)
        y1 = y0 + card_h
        draw_card(draw, (M, y0, W - M, y1), fill=RGB_WHITE, outline=RGB_BLACK, radius=16, width=2)

        header_h = 40 if compact else 54
        title_cy = y0 + header_h // 2 + 1
        acc_name = str(acc.get("name") or "AI")
        plan = str(acc.get("plan") or "").strip()
        windows = [w for w in (acc.get("windows") or []) if isinstance(w, dict)][:2]
        raw_detail = acc.get("detail") if isinstance(acc.get("detail"), dict) else None
        show_detail_row = bool(
            raw_detail
            and len(windows) == 1
            and (raw_detail.get("left") or raw_detail.get("right"))
        )
        header_note = ""
        if raw_detail and not show_detail_row:
            header_note = str(raw_detail.get("compact") or raw_detail.get("left") or "").strip()

        note_reserve = 0
        disp_note = ""
        if header_note:
            disp_note = truncate_text(draw, header_note, f_plan, 175)
            hn_w, _ = text_size(draw, disp_note, f_plan)
            note_reserve = hn_w + 14

        plan_reserve = 0
        disp_plan = ""
        if plan:
            disp_plan = truncate_text(draw, plan, f_plan, 150)
            pw_est, _ = text_size(draw, disp_plan, f_plan)
            plan_reserve = pw_est + 32

        max_name_w = max(110, (rx - lx) - plan_reserve - note_reserve)
        disp_name = truncate_text(draw, acc_name, f_acc_name, max_name_w)
        draw_sharp_text(img, (lx, title_cy), disp_name, f_acc_name, RGB_BLACK, anchor="lm")
        if disp_plan:
            nw, _ = text_size(draw, disp_name, f_acc_name)
            draw_pill(
                img, draw, lx + nw + 12, title_cy, disp_plan, f_plan,
                bg=RGB_WHITE, fg=RGB_BLACK, outline=RGB_BLACK,
                pad_x=9, pad_y=3, radius=7,
            )
        if disp_note:
            draw_sharp_text(img, (rx, title_cy), disp_note, f_plan, RGB_BLACK, anchor="rm")
        draw.line((lx, y0 + header_h, rx, y0 + header_h), fill=RGB_BLACK, width=2)

        if not windows:
            body_cy = (y0 + header_h + y1) // 2
            draw_sharp_text(
                img, ((lx + rx) // 2, body_cy),
                "暂未获取到额度数据",
                get_cjk_font(22, "regular"), RGB_BLACK, anchor="mm",
            )
            continue

        body_top = y0 + header_h + (4 if compact else 6)
        body_bot = y1 - (6 if compact else 8)
        bar_h = 16 if compact else 24
        tag_h = 22 if compact else 30
        row_span = 46 if compact else 68
        row_gap = 6 if compact else 10
        detail_h = (28 if compact else 40) if show_detail_row else 0
        total_rows_h = (
            len(windows) * row_span
            + max(0, len(windows) - 1) * row_gap
            + ((row_gap + detail_h) if show_detail_row else 0)
        )
        start_wy = body_top + max(0, (body_bot - body_top - total_rows_h) // 2)

        for wi, win in enumerate(windows):
            wy = start_wy + wi * (row_span + row_gap)
            if wi > 0:
                sep_y = wy - (row_gap // 2 + 1)
                for dx in range(lx, rx, 9):
                    draw.line((dx, sep_y, min(dx + 4, rx), sep_y), fill=RGB_BLACK, width=1)

            w_name = str(win.get("name") or "5h")
            used_pct = float(win.get("used_pct", 0.0))
            time_pct = win.get("time_pct")
            pace = float(win.get("pace", 0.0))
            reset_in = str(win.get("reset_in") or "未激活")

            col = pace_to_color(pace, yellow_min=yellow_min, red_above=red_above)
            is_red = col == RGB_RED

            bar_y0 = wy + (7 if compact else 8)
            bar_cy = bar_y0 + bar_h // 2

            draw_pill(
                img, draw, lx, bar_cy, w_name, f_win_tag,
                bg=RGB_BLACK, fg=RGB_WHITE,
                radius=7, fixed_w=win_tag_w, fixed_h=tag_h,
            )
            draw_solid_progress_bar(
                draw, bar_x0, bar_y0, bar_w, bar_h,
                used_pct=used_pct,
                fill_color=col,
                time_pct=float(time_pct) if time_pct is not None else None,
            )
            draw_sharp_text(
                img, (rx, bar_cy + 1), f"{used_pct:.0f}%", f_pct,
                RGB_RED if is_red else RGB_BLACK, anchor="rm",
            )

            meta_y = wy + (35 if compact else 50)
            pace_txt = f"速度 {pace:.2f}x"
            draw_sharp_text(
                img, (bar_x0, meta_y), pace_txt, f_meta_b,
                RGB_RED if is_red else RGB_BLACK, anchor="lm",
            )
            draw_sharp_text(
                img, (rx, meta_y), truncate_text(draw, reset_in, f_meta, 210), f_meta,
                RGB_RED if is_red else RGB_BLACK, anchor="rm",
            )

        if show_detail_row and raw_detail is not None:
            dy = start_wy + len(windows) * row_span + row_gap
            sep_y = dy - (row_gap // 2 + 1)
            for dx in range(lx, rx, 9):
                draw.line((dx, sep_y, min(dx + 4, rx), sep_y), fill=RGB_BLACK, width=1)
            d_cy = dy + detail_h // 2
            d_tag = str(raw_detail.get("tag") or "额度").strip()
            d_left = str(raw_detail.get("left") or "").strip()
            d_right = str(raw_detail.get("right") or "").strip()

            draw_pill(
                img, draw, lx, d_cy, truncate_text(draw, d_tag, f_plan, win_tag_w - 6), f_plan,
                bg=RGB_WHITE, fg=RGB_BLACK, outline=RGB_BLACK,
                radius=7, fixed_w=win_tag_w, fixed_h=tag_h,
            )
            right_w = 0
            disp_right = ""
            if d_right:
                disp_right = truncate_text(draw, d_right, f_meta, 180)
                right_w, _ = text_size(draw, disp_right, f_meta)
                draw_sharp_text(img, (rx, d_cy), disp_right, f_meta, RGB_BLACK, anchor="rm")
            if d_left:
                max_left_w = max(120, (rx - bar_x0) - (right_w + 14 if right_w else 0))
                disp_left = truncate_text(draw, d_left, f_meta_b, max_left_w)
                draw_sharp_text(img, (bar_x0, d_cy), disp_left, f_meta_b, RGB_BLACK, anchor="lm")

    return img
