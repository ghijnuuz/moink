"""Offline Chinese lunar calendar (1900-2100) and statutory holiday countdown.

Holiday data is fetched once per year from NateScarlet/holiday-cn (jsDelivr CDN)
with timor.tech fallback and cached locally under ~/.cache/moink/.
Lunar dates are calculated purely locally with zero external dependencies.
"""

from __future__ import annotations

import json
import os
import tempfile
import urllib.request
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .daemon import DEFAULT_CACHE_DIR

# Standard Chinese lunar calendar bit-table for years 1900..2100 (201 entries).
# Bits [0..3]: leap month (0 = none), bit [16]: leap month is 30d (1) or 29d (0),
# bits [15..4]: months 1..12 are 30d (1) or 29d (0).
_LUNAR_INFO = (
    0x04BD8, 0x04AE0, 0x0A570, 0x054D5, 0x0D260, 0x0D950, 0x16554, 0x056A0, 0x09AD0, 0x055D2,
    0x04AE0, 0x0A5B6, 0x0A4D0, 0x0D250, 0x1D255, 0x0B540, 0x0D6A0, 0x0ADA2, 0x095B0, 0x14977,
    0x04970, 0x0A4B0, 0x0B4B5, 0x06A50, 0x06D40, 0x1AB54, 0x02B60, 0x09570, 0x052F2, 0x04970,
    0x06566, 0x0D4A0, 0x0EA50, 0x06E95, 0x05AD0, 0x02B60, 0x186E3, 0x092E0, 0x1C8D7, 0x0C950,
    0x0D4A0, 0x1D8A6, 0x0B550, 0x056A0, 0x1A5B4, 0x025D0, 0x092D0, 0x0D2B2, 0x0A950, 0x0B557,
    0x06CA0, 0x0B550, 0x15355, 0x04DA0, 0x0A5B0, 0x14573, 0x052B0, 0x0A9A8, 0x0E950, 0x06AA0,
    0x0AEA6, 0x0AB50, 0x04B60, 0x0AAE4, 0x0A570, 0x05260, 0x0F263, 0x0D950, 0x05B57, 0x056A0,
    0x096D0, 0x04DD5, 0x04AD0, 0x0A4D0, 0x0D4D4, 0x0D250, 0x0D558, 0x0B540, 0x0B6A0, 0x195A6,
    0x095B0, 0x049B0, 0x0A974, 0x0A4B0, 0x0B27A, 0x06A50, 0x06D40, 0x0AF46, 0x0AB60, 0x09570,
    0x04AF5, 0x04970, 0x064B0, 0x074A3, 0x0EA50, 0x06B58, 0x05AC0, 0x0AB60, 0x096D5, 0x092E0,
    0x0C960, 0x0D954, 0x0D4A0, 0x0DA50, 0x07552, 0x056A0, 0x0ABB7, 0x025D0, 0x092D0, 0x0CAB5,
    0x0A950, 0x0B4A0, 0x0BAA4, 0x0AD50, 0x055D9, 0x04BA0, 0x0A5B0, 0x15176, 0x052B0, 0x0A930,
    0x07954, 0x06AA0, 0x0AD50, 0x05B52, 0x04B60, 0x0A6E6, 0x0A4E0, 0x0D260, 0x0EA65, 0x0D530,
    0x05AA0, 0x076A3, 0x096D0, 0x04AFB, 0x04AD0, 0x0A4D0, 0x1D0B6, 0x0D250, 0x0D520, 0x0DD45,
    0x0B5A0, 0x056D0, 0x055B2, 0x049B0, 0x0A577, 0x0A4B0, 0x0AA50, 0x1B255, 0x06D20, 0x0ADA0,
    0x14B63, 0x09370, 0x049F8, 0x04970, 0x064B0, 0x168A6, 0x0EA50, 0x06B20, 0x1A6C4, 0x0AAE0,
    0x092E0, 0x0D2E3, 0x0C960, 0x0D557, 0x0D4A0, 0x0DA50, 0x05D55, 0x056A0, 0x0A6D0, 0x055D4,
    0x052D0, 0x0A9B8, 0x0A950, 0x0B4A0, 0x0B6A6, 0x0AD50, 0x055A0, 0x0ABA4, 0x0A5B0, 0x052B0,
    0x0B273, 0x06930, 0x07337, 0x06AA0, 0x0AD50, 0x14B55, 0x04B60, 0x0A570, 0x054E4, 0x0D160,
    0x0E968, 0x0D520, 0x0DAA0, 0x16AA6, 0x056D0, 0x04AE0, 0x0A9D4, 0x0A2D0, 0x0D150, 0x0F252,
    0x0D520,
)

_LUNAR_MONTHS = ("正月", "二月", "三月", "四月", "五月", "六月", "七月", "八月", "九月", "十月", "冬月", "腊月")
_LUNAR_DAYS = (
    "初一", "初二", "初三", "初四", "初五", "初六", "初七", "初八", "初九", "初十",
    "十一", "十二", "十三", "十四", "十五", "十六", "十七", "十八", "十九", "二十",
    "廿一", "廿二", "廿三", "廿四", "廿五", "廿六", "廿七", "廿八", "廿九", "三十",
)
WEEKDAY_SHORT_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def _leap_month(year: int) -> int:
    return _LUNAR_INFO[year - 1900] & 0xF


def _leap_days(year: int) -> int:
    if _leap_month(year):
        return 30 if (_LUNAR_INFO[year - 1900] & 0x10000) else 29
    return 0


def _month_days(year: int, month: int) -> int:
    return 30 if (_LUNAR_INFO[year - 1900] & (0x10000 >> month)) else 29


def _year_days(year: int) -> int:
    info = _LUNAR_INFO[year - 1900]
    total = 348
    mask = 0x8000
    while mask > 0x8:
        if info & mask:
            total += 1
        mask >>= 1
    return total + _leap_days(year)


def solar_to_lunar(d: date) -> Tuple[int, int, int, bool]:
    """Convert Gregorian date (1900-01-31..2100-12-31) to (lunar_year, lunar_month, lunar_day, is_leap)."""
    base = date(1900, 1, 31)
    offset = (d - base).days
    if offset < 0 or d.year > 2100:
        raise ValueError(f"Date out of supported lunar range: {d}")

    year = 1900
    while year <= 2100:
        yd = _year_days(year)
        if offset < yd:
            break
        offset -= yd
        year += 1

    leap = _leap_month(year)
    is_leap = False
    month = 1
    while month <= 12:
        if leap > 0 and month == leap + 1 and not is_leap:
            month -= 1
            is_leap = True
            md = _leap_days(year)
        else:
            md = _month_days(year, month)

        if offset < md:
            break
        offset -= md
        if is_leap and month == leap:
            is_leap = False
        month += 1

    return (year, month, offset + 1, is_leap)


def format_lunar_short(d: date) -> str:
    """Format Chinese lunar date like '冬月十九' or '闰六月初五'."""
    try:
        _ly, lm, ld, is_leap = solar_to_lunar(d)
    except ValueError:
        return ""
    m_str = ("闰" if is_leap else "") + _LUNAR_MONTHS[lm - 1]
    d_str = _LUNAR_DAYS[ld - 1]
    return f"{m_str}{d_str}"


# ── Statutory Holiday Fetch + Yearly Local Cache ────────────────────────────

def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _http_get_json(url: str, timeout: float = 6.0) -> Optional[dict]:
    req = urllib.request.Request(url, headers={"User-Agent": "moink-cli/0.3"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _normalize_holiday_cn(raw: dict, year: int) -> Optional[List[Dict[str, object]]]:
    days = raw.get("days")
    if not isinstance(days, list):
        return None
    out: List[Dict[str, object]] = []
    for item in days:
        if not isinstance(item, dict):
            continue
        ds = str(item.get("date", "")).strip()
        name = str(item.get("name", "")).strip()
        if len(ds) != 10 or not name:
            continue
        out.append({"date": ds, "name": name, "is_off": bool(item.get("isOffDay", False))})
    return out if out else None


def _normalize_timor(raw: dict, year: int) -> Optional[List[Dict[str, object]]]:
    if raw.get("code") != 0:
        return None
    hol = raw.get("holiday")
    if not isinstance(hol, dict):
        return None
    out: List[Dict[str, object]] = []
    for mmdd, item in hol.items():
        if not isinstance(item, dict):
            continue
        ds = str(item.get("date") or f"{year}-{mmdd}").strip()
        name = str(item.get("name", "")).strip()
        if len(ds) != 10 or not name:
            continue
        out.append({"date": ds, "name": name, "is_off": bool(item.get("holiday", False))})
    out.sort(key=lambda x: str(x["date"]))
    return out if out else None


def load_year_holidays(
    year: int,
    *,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    allow_network: bool = True,
    timeout: float = 6.0,
) -> List[Dict[str, object]]:
    """Load Chinese statutory holidays for `year` (yearly local cache -> holiday-cn CDN -> timor.tech)."""
    cache_file = cache_dir / f"holidays_{year}.json"
    if cache_file.exists():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and isinstance(cached.get("days"), list):
                return cached["days"]
        except Exception:
            pass

    if not allow_network:
        return []

    sources = [
        (f"https://cdn.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{year}.json", _normalize_holiday_cn),
        (f"https://fastly.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{year}.json", _normalize_holiday_cn),
        (f"https://timor.tech/api/holiday/year/{year}", _normalize_timor),
    ]
    for url, parser in sources:
        raw = _http_get_json(url, timeout=timeout)
        if not raw:
            continue
        parsed = parser(raw, year)
        if parsed:
            try:
                _atomic_write_json(cache_file, {"year": year, "source": url, "days": parsed})
            except OSError:
                pass
            return parsed
    return []


def compute_holiday_note(
    today: date,
    *,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    allow_network: bool = True,
    days_by_year: Optional[Dict[int, List[Dict[str, object]]]] = None,
) -> str:
    """Compute a concise status/countdown string like '距元旦 4 天' / '元旦假期中' / '今日调休上班'."""
    entries: List[Dict[str, object]] = []
    years = [today.year, today.year + 1] if today.month >= 11 else [today.year]
    for yr in years:
        if days_by_year is not None and yr in days_by_year:
            entries.extend(days_by_year[yr])
        else:
            entries.extend(load_year_holidays(yr, cache_dir=cache_dir, allow_network=allow_network))

    by_date: Dict[date, Dict[str, object]] = {}
    for item in entries:
        try:
            d = date.fromisoformat(str(item["date"]))
        except Exception:
            continue
        by_date[d] = item

    # Check if today is a statutory holiday or compensatory workday
    if today in by_date:
        info = by_date[today]
        name = _short_holiday_name(str(info.get("name", "")))
        if info.get("is_off"):
            return f"{name}假期中"
        return "今日调休上班"

    # Find nearest upcoming statutory off-day
    upcoming: Optional[Tuple[int, str]] = None
    for d, info in sorted(by_date.items()):
        if d <= today or not info.get("is_off"):
            continue
        delta = (d - today).days
        upcoming = (delta, _short_holiday_name(str(info.get("name", ""))))
        break

    # Cross-year fallback: if next year's holiday JSON isn't published yet in late Dec,
    # still count down cleanly to Jan 1 元旦!
    if upcoming is None and today.month == 12:
        nyd = date(today.year + 1, 1, 1)
        delta = (nyd - today).days
        if delta > 0:
            upcoming = (delta, "元旦")

    if upcoming is not None:
        delta, name = upcoming
        if delta == 1:
            return f"明天放{name}"
        return f"距{name} {delta} 天"

    # Generic weekday/weekend fallback when completely offline with empty cache
    wd = today.weekday()
    if wd >= 5:
        return "周末愉快"
    rem = 5 - wd
    return f"距周末 {rem} 天"


def _short_holiday_name(name: str) -> str:
    s = name.strip()
    for suffix in ("节", "假期"):
        if len(s) >= 3 and s.endswith(suffix):
            s = s[: -len(suffix)]
    # Keep well-known 2-char names crisp (元旦 / 春节 / 清明 / 劳动 / 端午 / 中秋 / 国庆)
    if s == "劳动":
        return "五一"
    return s[:4]


def build_calendar_payload(
    today: Optional[date] = None,
    *,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    allow_network: bool = True,
    days_by_year: Optional[Dict[int, List[Dict[str, object]]]] = None,
) -> Dict[str, object]:
    """Build structured calendar fields for the portrait calendar_weather template."""
    d = today or date.today()
    iso_week = d.isocalendar()[1]
    return {
        "date": d.isoformat(),
        "year": d.year,
        "month": d.month,
        "day": d.day,
        "weekday": WEEKDAY_SHORT_ZH[d.weekday()],
        "week_num": iso_week,
        "lunar": format_lunar_short(d),
        "holiday_note": compute_holiday_note(
            d,
            cache_dir=cache_dir,
            allow_network=allow_network,
            days_by_year=days_by_year,
        ),
    }
