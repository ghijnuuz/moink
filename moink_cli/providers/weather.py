"""Zero-API-key weather provider with uapis.cn primary and Open-Meteo fallback."""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from ..lunar import WEEKDAY_SHORT_ZH


def _http_get_json(url: str, timeout: float = 8.0) -> Optional[dict]:
    req = urllib.request.Request(url, headers={"User-Agent": "moink-cli/0.3"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def map_cn_weather_icon(text: str) -> str:
    s = (text or "").strip()
    if "雷" in s:
        return "thunder"
    if "雪" in s or "冰雹" in s:
        return "snow"
    if "雨" in s:
        return "rain"
    if any(tok in s for tok in ("雾", "霾", "沙", "尘")):
        return "haze"
    if "阴" in s:
        return "cloudy"
    if "云" in s:
        return "partly_cloudy"
    if "晴" in s:
        return "sun"
    return "cloudy"


def map_wmo_weather(code: int) -> tuple[str, str]:
    """Return (chinese_label, icon_kind) for WMO weather code."""
    if code == 0:
        return ("晴", "sun")
    if code in (1, 2):
        return ("多云", "partly_cloudy")
    if code == 3:
        return ("阴", "cloudy")
    if code in (45, 48):
        return ("雾", "haze")
    if 51 <= code <= 57:
        return ("小雨", "rain")
    if 61 <= code <= 67 or 80 <= code <= 82:
        return ("雨", "rain")
    if 71 <= code <= 77 or code in (85, 86):
        return ("雪", "snow")
    if code >= 95:
        return ("雷雨", "thunder")
    return ("多云", "partly_cloudy")


def _short_wind(direction: str, power: str) -> str:
    d = (direction or "").strip()
    p = (power or "").strip()
    if p and not p.endswith("级") and p[-1].isdigit():
        p = f"{p}级"
    if d and p:
        # Keep concise for 3.98" card (e.g. "北风 3级" / "西南 微风" / "东北 1-3级")
        if len(d) >= 3 and d.endswith("风"):
            d = d[:-1]
        return f"{d} {p}"
    return d or p or "--"


def _day_prefix(idx: int) -> str:
    return ("今天", "明天", "后天")[idx] if idx < 3 else f"+{idx}天"


def _parse_uapis(raw: dict, fallback_city: str = "") -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict) or "temperature" not in raw:
        return None
    try:
        temp = int(round(float(raw["temperature"])))
    except (TypeError, ValueError):
        return None

    feels_raw = raw.get("feels_like")
    try:
        feels = int(round(float(feels_raw))) if feels_raw is not None else temp
    except (TypeError, ValueError):
        feels = temp

    hum_raw = raw.get("humidity")
    try:
        humidity = int(round(float(hum_raw))) if hum_raw is not None else None
    except (TypeError, ValueError):
        humidity = None

    aqi_raw = raw.get("aqi")
    try:
        aqi = int(round(float(aqi_raw))) if aqi_raw is not None else None
    except (TypeError, ValueError):
        aqi = None

    city = str(raw.get("city") or fallback_city or "本地").strip()
    if city.endswith("市") and len(city) >= 3:
        city = city[:-1]

    cond = str(raw.get("weather") or "多云").strip()
    icon = map_cn_weather_icon(cond)
    aqi_cat = _short_aqi_category(str(raw.get("aqi_category") or ""), aqi)

    wind = _short_wind(str(raw.get("wind_direction") or ""), str(raw.get("wind_power") or ""))

    fc_out: List[Dict[str, Any]] = []
    fc_raw = raw.get("forecast")
    today_d = date.today()
    if isinstance(fc_raw, list):
        # Skip stale yesterday entries around midnight when a 7-day array is present
        filtered: List[dict] = []
        for item in fc_raw:
            if not isinstance(item, dict):
                continue
            ds = str(item.get("date") or "").strip()
            if len(ds) == 10:
                try:
                    if date.fromisoformat(ds) < today_d:
                        continue
                except ValueError:
                    pass
            filtered.append(item)
        candidates = filtered[:3] if len(filtered) >= 2 else [x for x in fc_raw[:3] if isinstance(x, dict)]
        for idx, item in enumerate(candidates):
            ds = str(item.get("date") or "").strip()
            wd = ""
            day_lbl = _day_prefix(idx)
            if len(ds) == 10:
                try:
                    item_d = date.fromisoformat(ds)
                    wd = WEEKDAY_SHORT_ZH[item_d.weekday()]
                    delta = (item_d - today_d).days
                    if 0 <= delta <= 2:
                        day_lbl = _day_prefix(delta)
                except ValueError:
                    pass
            if not wd:
                wk = str(item.get("week") or "")
                wd = wk.replace("星期", "周") if wk.startswith("星期") else wk
            wday = str(item.get("weather_day") or item.get("weather_night") or cond).strip()
            w_icon = map_cn_weather_icon(wday)
            # If night has rain/snow while day is cloudy, promote alert so user brings umbrella
            wnight = str(item.get("weather_night") or "").strip()
            night_icon = map_cn_weather_icon(wnight)
            if w_icon not in ("rain", "snow", "thunder") and night_icon in ("rain", "snow", "thunder"):
                wday = wnight
                w_icon = night_icon
            try:
                tmin = int(round(float(item.get("temp_min", temp))))
                tmax = int(round(float(item.get("temp_max", temp))))
            except (TypeError, ValueError):
                tmin, tmax = temp, temp
            fc_out.append(
                {
                    "date": ds,
                    "day_label": day_lbl,
                    "weekday": wd,
                    "condition": wday[:4],
                    "icon": w_icon,
                    "temp_min": tmin,
                    "temp_max": tmax,
                    "alert": w_icon in ("rain", "snow", "thunder"),
                }
            )

    payload: Dict[str, Any] = {
        "source": "uapis",
        "city": city,
        "condition": cond[:4],
        "icon": icon,
        "temp": temp,
        "feels_like": feels,
        "humidity": humidity,
        "wind": wind,
        "aqi": aqi,
        "aqi_category": aqi_cat,
        "forecast": fc_out,
        "fetched_at": datetime.now().strftime("%H:%M"),
    }
    payload["tip"] = build_weather_tip(payload)
    return payload


def _aqi_category(aqi: int) -> str:
    if aqi <= 50:
        return "优"
    if aqi <= 100:
        return "良"
    if aqi <= 150:
        return "轻污"
    if aqi <= 200:
        return "中污"
    if aqi <= 300:
        return "重污"
    return "严污"


def _short_aqi_category(raw: str, aqi: Optional[int]) -> str:
    s = (raw or "").strip()
    mapping = {
        "优": "优",
        "良": "良",
        "轻度污染": "轻污",
        "中度污染": "中污",
        "重度污染": "重污",
        "严重污染": "严污",
    }
    if s in mapping:
        return mapping[s]
    if "污染" in s and len(s) >= 2:
        return f"{s[0]}污"
    if s:
        return s[:2]
    return _aqi_category(aqi) if aqi is not None else ""


def _fetch_open_meteo(city: str, timeout: float = 8.0) -> Optional[Dict[str, Any]]:
    lat: Optional[float] = None
    lon: Optional[float] = None
    disp_city = city.strip()

    if disp_city:
        q = urllib.parse.quote(disp_city)
        geo = _http_get_json(
            f"https://geocoding-api.open-meteo.com/v1/search?name={q}&count=1&language=zh&format=json",
            timeout=timeout,
        )
        results = geo.get("results") if isinstance(geo, dict) else None
        if isinstance(results, list) and results:
            lat = float(results[0]["latitude"])
            lon = float(results[0]["longitude"])
            disp_city = str(results[0].get("name") or disp_city)
    else:
        ip_info = _http_get_json("http://ip-api.com/json/?lang=zh-CN", timeout=timeout)
        if isinstance(ip_info, dict) and "lat" in ip_info and "lon" in ip_info:
            lat = float(ip_info["lat"])
            lon = float(ip_info["lon"])
            disp_city = str(ip_info.get("city") or "本地")

    if lat is None or lon is None:
        return None

    url = (
        f"https://api.open-meteo.com/v1/forecast?latitude={lat:.4f}&longitude={lon:.4f}"
        "&current=temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m"
        "&daily=weather_code,temperature_2m_max,temperature_2m_min"
        "&timezone=auto&forecast_days=3"
    )
    raw = _http_get_json(url, timeout=timeout)
    if not isinstance(raw, dict) or not isinstance(raw.get("current"), dict):
        return None

    cur = raw["current"]
    temp = int(round(float(cur.get("temperature_2m", 0))))
    feels = int(round(float(cur.get("apparent_temperature", temp))))
    hum = int(round(float(cur.get("relative_humidity_2m", 50))))
    wmo = int(cur.get("weather_code", 0))
    cond, icon = map_wmo_weather(wmo)
    wind_kmh = float(cur.get("wind_speed_10m", 0.0))
    wind_lvl = _kmh_to_beaufort(wind_kmh)

    fc_out: List[Dict[str, Any]] = []
    daily = raw.get("daily")
    if isinstance(daily, dict):
        dates = daily.get("time") or []
        codes = daily.get("weather_code") or []
        tmaxs = daily.get("temperature_2m_max") or []
        tmins = daily.get("temperature_2m_min") or []
        for idx in range(min(3, len(dates), len(codes), len(tmaxs), len(tmins))):
            ds = str(dates[idx])
            try:
                wd = WEEKDAY_SHORT_ZH[date.fromisoformat(ds).weekday()]
            except ValueError:
                wd = ""
            d_cond, d_icon = map_wmo_weather(int(codes[idx]))
            fc_out.append(
                {
                    "date": ds,
                    "day_label": _day_prefix(idx),
                    "weekday": wd,
                    "condition": d_cond,
                    "icon": d_icon,
                    "temp_min": int(round(float(tmins[idx]))),
                    "temp_max": int(round(float(tmaxs[idx]))),
                    "alert": d_icon in ("rain", "snow", "thunder"),
                }
            )

    if disp_city.endswith("市") and len(disp_city) >= 3:
        disp_city = disp_city[:-1]

    payload: Dict[str, Any] = {
        "source": "open-meteo",
        "city": disp_city or "本地",
        "condition": cond,
        "icon": icon,
        "temp": temp,
        "feels_like": feels,
        "humidity": hum,
        "wind": f"风 {wind_lvl}级",
        "aqi": None,
        "aqi_category": "",
        "forecast": fc_out,
        "fetched_at": datetime.now().strftime("%H:%M"),
    }
    payload["tip"] = build_weather_tip(payload)
    return payload


def _kmh_to_beaufort(kmh: float) -> int:
    thresholds = (1, 5, 11, 19, 28, 38, 49, 61, 74, 88)
    for lvl, t in enumerate(thresholds):
        if kmh <= t:
            return lvl
    return 10


def build_weather_tip(wx: Dict[str, Any]) -> str:
    """Generate a concise Chinese office commute tip from real weather & 3-day forecast."""
    parts: List[str] = []
    fc = wx.get("forecast") if isinstance(wx.get("forecast"), list) else []
    cur_icon = str(wx.get("icon") or "")
    temp = wx.get("temp")
    aqi = wx.get("aqi")

    # 1. Precipitation / severe weather alert (highest priority)
    precip_note = ""
    if cur_icon in ("rain", "thunder"):
        precip_note = "今日有雨带伞"
    elif cur_icon == "snow":
        precip_note = "今日有雪注意防滑"
    else:
        for idx, day in enumerate(fc[:3]):
            if not isinstance(day, dict):
                continue
            d_icon = str(day.get("icon") or "")
            if d_icon in ("rain", "thunder"):
                lbl = "今日" if idx == 0 else (str(day.get("weekday") or day.get("day_label") or "近期"))
                precip_note = f"{lbl}有雨带伞"
                break
            if d_icon == "snow":
                lbl = "今日" if idx == 0 else (str(day.get("weekday") or day.get("day_label") or "近期"))
                precip_note = f"{lbl}有雪防滑"
                break

    # 2. Diurnal temperature swing / extreme temp advice
    temp_note = ""
    if fc and isinstance(fc[0], dict):
        try:
            tmin = int(fc[0]["temp_min"])
            tmax = int(fc[0]["temp_max"])
            swing = tmax - tmin
            if tmax >= 34:
                temp_note = "高温注意防暑"
            elif tmin <= 2:
                temp_note = "气温偏低注意保暖"
            elif swing >= 8:
                temp_note = f"温差 {swing}°C 注意添衣"
        except (KeyError, TypeError, ValueError):
            pass
    elif isinstance(temp, (int, float)):
        if temp >= 34:
            temp_note = "高温注意防暑"
        elif temp <= 4:
            temp_note = "天气较冷注意保暖"

    if isinstance(aqi, int) and aqi > 150:
        aqi_note = f"AQI {aqi} 注意防护"
        if precip_note:
            parts.extend([precip_note, aqi_note])
        else:
            parts.append(aqi_note)
            if temp_note:
                parts.append(temp_note)
    else:
        if temp_note:
            parts.append(temp_note)
        if precip_note:
            parts.append(precip_note)
        if not parts and isinstance(aqi, int) and aqi > 100:
            parts.append(f"AQI {aqi} 注意防护")
    if not parts:
        parts.append("天气舒适 · 适宜通勤出行")

    return " · ".join(parts[:2])


def fetch_weather(city: str = "", *, timeout: float = 8.0) -> Optional[Dict[str, Any]]:
    """Fetch live weather + 3-day forecast (uapis.cn primary, Open-Meteo fallback)."""
    c = (city or "").strip()
    if c:
        url = f"https://uapis.cn/api/v1/misc/weather?extended=true&forecast=true&city={urllib.parse.quote(c)}"
    else:
        url = "https://uapis.cn/api/v1/misc/weather?extended=true&forecast=true"

    raw = _http_get_json(url, timeout=timeout)
    parsed = _parse_uapis(raw, fallback_city=c) if raw else None
    if parsed is not None:
        return parsed

    return _fetch_open_meteo(c, timeout=timeout)
