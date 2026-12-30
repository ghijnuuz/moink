"""Unit tests for the office portrait multi-page rotation, lunar/holiday, weather,
standalone agy/codex/command AI quota providers, big-font 4-color templates, and launchd config mode.
"""

from __future__ import annotations

import json
import plistlib
import subprocess
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

from PIL import Image

from moink_cli.base_client import MoinkBusyError
from moink_cli.carousel import (
    collect_page_data,
    init_office_config,
    load_config,
    load_state,
    merge_source_cache,
    parse_duration_seconds,
    run_carousel_tick,
    save_state,
)
from moink_cli.daemon import (
    get_service_status,
    push_instance_lock,
    read_service_logs,
    start_service,
)
from moink_cli.doctor import check_service
from moink_cli.lunar import build_calendar_payload, compute_holiday_note, format_lunar_short, solar_to_lunar
from moink_cli.palette import RGB_BLACK, RGB_RED, RGB_WHITE, RGB_YELLOW
from moink_cli.protocol import (
    FRAME_HDR_LEN,
    PANEL_A0,
    PORTRAIT_H,
    PORTRAIT_W,
    encode_image_to_frame,
    frame_tag64_hex,
    parse_frame_header,
)
from moink_cli.providers.ai_quota import (
    _read_jsonrpc_response,
    collect_ai_quota,
    format_reset_in,
    parse_agy_usage_windows,
    parse_codex_rate_limits,
    parse_timestamp_sec,
)
from moink_cli.providers.weather import _parse_uapis, build_weather_tip
from moink_cli.templates import render_template
from moink_cli.templates.ai_quota import pace_to_color


ALLOWED_4COLORS = {RGB_BLACK, RGB_WHITE, RGB_YELLOW, RGB_RED}


class _FakeClient:
    """Minimal in-memory MoInk client mimicking firmware tag64 dedup."""

    def __init__(self) -> None:
        self.port = "usb:mock"
        self.device_id = "TEST"
        self.live = False
        self.tag = "0" * 16
        self.pushes = 0

    def __enter__(self) -> "_FakeClient":
        return self

    def __exit__(self, *_exc) -> None:
        return None

    def ping(self, *, keepalive: bool = False) -> dict:
        return {
            "status": "PONG",
            "id": self.device_id,
            "disp": "0",
            "wp_act": "0",
            "disp_err": "0",
            "live": "1" if self.live else "0",
            "tag": self.tag,
        }

    def push_frame(self, frame: bytes, *, wait_done: bool = False) -> dict:
        self.pushes += 1
        self.live = True
        self.tag = frame_tag64_hex(frame)
        return {"status": "OK", "tag": self.tag}


def _assert_valid_portrait_4color(tc: unittest.TestCase, img: Image.Image) -> None:
    tc.assertEqual(img.size, (PORTRAIT_W, PORTRAIT_H))
    colors = set(img.get_flattened_data())
    tc.assertTrue(colors.issubset(ALLOWED_4COLORS), f"Unexpected colors: {colors - ALLOWED_4COLORS}")
    frame = encode_image_to_frame(img, dither="none", panel=1)
    tc.assertEqual(len(frame), 106000)


class TestLunarAndHoliday(unittest.TestCase):
    def test_known_lunar_dates_2026(self) -> None:
        self.assertEqual(solar_to_lunar(date(2026, 2, 17)), (2026, 1, 1, False))
        self.assertEqual(format_lunar_short(date(2026, 2, 17)), "正月初一")
        self.assertEqual(format_lunar_short(date(2026, 9, 25)), "八月十五")
        self.assertEqual(format_lunar_short(date(2026, 12, 28)), "冬月二十")

    def test_holiday_countdown_and_cross_year_fallback(self) -> None:
        days_2026 = [
            {"date": "2026-10-01", "name": "国庆节", "is_off": True},
            {"date": "2026-10-10", "name": "国庆节", "is_off": False},
        ]
        self.assertEqual(
            compute_holiday_note(date(2026, 9, 27), allow_network=False, days_by_year={2026: days_2026}),
            "距国庆 4 天",
        )
        self.assertEqual(
            compute_holiday_note(date(2026, 10, 1), allow_network=False, days_by_year={2026: days_2026}),
            "国庆假期中",
        )
        self.assertEqual(
            compute_holiday_note(date(2026, 10, 10), allow_network=False, days_by_year={2026: days_2026}),
            "今日调休上班",
        )
        self.assertEqual(
            compute_holiday_note(date(2026, 12, 28), allow_network=False, days_by_year={2026: [], 2027: []}),
            "距元旦 4 天",
        )


class TestWeatherProvider(unittest.TestCase):
    def test_parse_uapis_and_tip_generation(self) -> None:
        raw = {
            "city": "上海市",
            "weather": "多云",
            "temperature": 14,
            "feels_like": 12,
            "humidity": 52,
            "wind_direction": "北风",
            "wind_power": "3",
            "aqi": 32,
            "aqi_category": "优",
            "forecast": [
                {"date": date.today().isoformat(), "temp_min": 7, "temp_max": 16, "weather_day": "多云", "weather_night": "多云"},
                {"date": date.fromordinal(date.today().toordinal() + 1).isoformat(), "temp_min": 6, "temp_max": 16, "weather_day": "晴", "weather_night": "晴"},
                {"date": date.fromordinal(date.today().toordinal() + 2).isoformat(), "temp_min": 9, "temp_max": 13, "weather_day": "小雨", "weather_night": "阴"},
            ],
        }
        parsed = _parse_uapis(raw, fallback_city="上海")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["city"], "上海")
        self.assertEqual(parsed["aqi"], 32)
        self.assertEqual(len(parsed["forecast"]), 3)
        self.assertTrue(parsed["forecast"][2]["alert"])
        self.assertIn("带伞", parsed["tip"])
        self.assertIn("温差", parsed["tip"])

    def test_tip_fallback_clear(self) -> None:
        tip = build_weather_tip({"icon": "sun", "temp": 22, "aqi": 40, "forecast": []})
        self.assertIn("适宜", tip)

    def test_wind_text_does_not_append_ji_to_weifeng(self) -> None:
        raw = {
            "city": "上海",
            "weather": "晴",
            "temperature": 1,
            "wind_direction": "西南风",
            "wind_power": "微风",
        }
        parsed = _parse_uapis(raw, fallback_city="上海")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["wind"], "西南 微风")

    def test_aqi_category_normalization_and_severe_aqi_tip(self) -> None:
        cases = [
            ("轻度污染", 125, "轻污"),
            ("中度污染", 175, "中污"),
            ("重度污染", 245, "重污"),
            ("严重污染", 320, "严污"),
        ]
        for raw_cat, aqi_val, expected in cases:
            parsed = _parse_uapis(
                {
                    "city": "北京",
                    "weather": "霾",
                    "temperature": 6,
                    "aqi": aqi_val,
                    "aqi_category": raw_cat,
                    "forecast": [
                        {"date": date.today().isoformat(), "temp_min": 0, "temp_max": 10, "weather_day": "霾", "weather_night": "晴"}
                    ],
                }
            )
            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertEqual(parsed["aqi_category"], expected)
            if aqi_val > 150:
                self.assertIn(f"AQI {aqi_val}", parsed["tip"])


class TestAIQuotaProviderAndPaceColors(unittest.TestCase):
    def test_pace_color_thresholds_0_8_to_1_2(self) -> None:
        self.assertEqual(pace_to_color(0.0), RGB_BLACK)
        self.assertEqual(pace_to_color(0.79), RGB_BLACK)
        self.assertEqual(pace_to_color(0.80), RGB_YELLOW)
        self.assertEqual(pace_to_color(1.00), RGB_YELLOW)
        self.assertEqual(pace_to_color(1.20), RGB_YELLOW)
        self.assertEqual(pace_to_color(1.21), RGB_RED)
        self.assertEqual(pace_to_color(1.66), RGB_RED)

    def test_format_reset_in_contract(self) -> None:
        self.assertEqual(format_reset_in(None), "未激活")
        self.assertEqual(format_reset_in(25), "<1m后重置")
        self.assertEqual(format_reset_in(45 * 60), "45m后重置")
        self.assertEqual(format_reset_in(2 * 3600 + 30 * 60), "2h30m后重置")
        self.assertEqual(format_reset_in(3 * 86400 + 12 * 3600), "3天12h后重置")
        self.assertEqual(format_reset_in(5 * 86400), "5天后重置")

    def test_direct_agy_codex_and_company_extension(self) -> None:
        now = 1_798_387_424.0
        agy_data = {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {"window": "weekly", "remaining_fraction": 0.62, "reset_time": int(now + 302400)},
                        {"window": "5h", "remaining_fraction": 0.38, "reset_time": int(now + 9000)},
                    ],
                }
            ]
        }
        codex_result = {
            "rateLimits": {
                "limitId": "codex",
                "planType": "plus",
                "primary": {"usedPercent": 28, "windowDurationMins": 300, "resetsAt": int(now + 11400)},
                "secondary": {"usedPercent": 46, "windowDurationMins": 10080, "resetsAt": int(now + 259200)},
            }
        }
        with tempfile.TemporaryDirectory() as td:
            ext_json = Path(td) / "company.json"
            ext_json.write_text(
                json.dumps(
                    {
                        "name": "公司内部 AI Plan",
                        "plan": "企业版",
                        "windows": [
                            {"name": "周", "used_pct": 48, "time_pct": 29, "reset_in": "5天后重置"},
                            {"name": "月", "used_pct": 92, "time_pct": 87, "reset_in": "4天后重置"},
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            accounts_cfg = [
                {"name": "Antigravity", "plan": "PRO", "source": "agy", "bucket_group": "Gemini Models"},
                {"name": "Codex", "plan": "", "source": "codex"},
                {"name": "公司内部 AI Plan", "plan": "企业版", "source": "json_file", "path": str(ext_json)},
            ]
            data = collect_ai_quota(
                accounts_cfg,
                agy_usage_data=agy_data,
                codex_rate_limits=codex_result,
                now_ts=now,
            )

        self.assertEqual(len(data["accounts"]), 3)
        ag, cx, co = data["accounts"]
        self.assertEqual(ag["plan"], "PRO")
        self.assertEqual([w["name"] for w in ag["windows"]], ["5h", "周"])
        self.assertAlmostEqual(ag["windows"][0]["used_pct"], 62.0, places=1)
        self.assertAlmostEqual(ag["windows"][0]["pace"], 1.24, places=2)
        self.assertEqual(ag["windows"][0]["reset_in"], "2h30m后重置")

        self.assertEqual(cx["plan"], "PLUS")
        self.assertEqual([w["name"] for w in cx["windows"]], ["5h", "周"])
        self.assertEqual(cx["windows"][0]["used_pct"], 28.0)
        self.assertEqual(cx["windows"][1]["reset_in"], "3天后重置")

        self.assertEqual(co["name"], "公司内部 AI Plan")
        self.assertAlmostEqual(co["windows"][0]["pace"], 1.66, places=2)

    def test_parse_codex_rate_limits_by_limit_id(self) -> None:
        now = 1_798_387_424.0
        payload = {
            "rateLimits": {
                "limitId": "codex",
                "planType": "pro",
                "primary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": int(now + 9000)},
                "secondary": {"usedPercent": 20, "windowDurationMins": 10080, "resetsAt": int(now + 302400)},
            },
            "rateLimitsByLimitId": {
                "codex_spark": {
                    "limitId": "codex_spark",
                    "planType": "plus",
                    "primary": {"usedPercent": 60, "windowDurationMins": 300, "resetsAt": int(now + 9000)},
                    "secondary": {"usedPercent": 40, "windowDurationMins": 10080, "resetsAt": int(now + 302400)},
                }
            },
        }
        wins_default, plan_default = parse_codex_rate_limits(payload, now_ts=now)
        self.assertEqual(plan_default, "PRO")
        self.assertEqual([w["name"] for w in wins_default], ["5h", "周"])
        self.assertAlmostEqual(wins_default[0]["pace"], 0.2, places=2)

        wins_by_id, plan_by_id = parse_codex_rate_limits(payload, limit_id="codex_spark", now_ts=now)
        self.assertEqual(plan_by_id, "PLUS")
        self.assertEqual(wins_by_id[0]["used_pct"], 60.0)
        self.assertAlmostEqual(wins_by_id[0]["pace"], 1.2, places=2)

    def test_agy_window_duration_timestamp_isolation_and_jsonrpc_filtering(self) -> None:
        import os

        now = 1_798_387_424.0
        agy_data = {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {"window": "7d", "remaining_fraction": None, "reset_time": int(now + 302400)},
                        {"window": "session", "remaining_fraction": 0.5, "reset_time": int(now + 9000)},
                        {"window": "7d", "remaining_fraction": 0.6, "reset_time": int(now + 302400)},
                    ],
                }
            ]
        }
        wins = parse_agy_usage_windows(agy_data, now_ts=now)
        self.assertEqual([w["name"] for w in wins], ["5h", "周"])
        self.assertAlmostEqual(wins[0]["time_pct"], 50.0, places=1)
        self.assertAlmostEqual(wins[0]["pace"], 1.0, places=2)
        self.assertAlmostEqual(wins[1]["time_pct"], 50.0, places=1)

        # Timestamp edge cases
        for bad in (0, -10, "0", "-5", "nan", "inf", True, False):
            self.assertIsNone(parse_timestamp_sec(bad), f"Expected None for {bad!r}")

        # Failed agy CLI is only invoked once across multiple agy accounts; malformed static entry doesn't crash others
        with mock.patch("moink_cli.providers.ai_quota.fetch_agy_usage_cli", return_value=None) as m_agy:
            res = collect_ai_quota(
                [
                    {"name": "A1", "source": "agy"},
                    {"name": "A2", "source": "agy"},
                    {"name": "BadStatic", "source": "static", "windows": [{"name": "5h", "used_pct": "not-a-num"}]},
                    {"name": "GoodStatic", "source": "static", "plan": "OK", "windows": [{"name": "5h", "used_pct": 25, "time_pct": 50}]},
                ],
                now_ts=now,
            )
        self.assertEqual(m_agy.call_count, 1)
        self.assertEqual([a["name"] for a in res["accounts"]], ["GoodStatic"])

        # JSON-RPC reader ignores server-initiated request with colliding integer id
        r_fd, w_fd = os.pipe()
        try:
            payload_bytes = (
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "server/ping", "params": {}}) + "\n"
                + json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}) + "\n"
            ).encode("utf-8")
            os.write(w_fd, payload_bytes)
            os.close(w_fd)
            w_fd = -1

            class _FakeProc:
                def __init__(self, fd: int) -> None:
                    self.stdout = os.fdopen(fd, "rb", buffering=0)

                def poll(self):
                    return None

            proc = _FakeProc(r_fd)
            r_fd = -1
            try:
                msg = _read_jsonrpc_response(proc, 1, 1e18)  # type: ignore[arg-type]
            finally:
                proc.stdout.close()
            self.assertIsNotNone(msg)
            assert msg is not None
            self.assertEqual(msg.get("result"), {"ok": True})
        finally:
            if w_fd >= 0:
                os.close(w_fd)
            if r_fd >= 0:
                os.close(r_fd)


class TestBigFontTemplates(unittest.TestCase):
    def test_calendar_weather_renders_strict_4color(self) -> None:
        cal = build_calendar_payload(date(2026, 12, 28), allow_network=False, days_by_year={2026: [], 2027: []})
        wx = {
            "city": "上海",
            "condition": "多云",
            "icon": "partly_cloudy",
            "temp": 14,
            "feels_like": 12,
            "humidity": 52,
            "wind": "北风 3级",
            "aqi": 32,
            "aqi_category": "优",
            "forecast": [
                {"day_label": "今天", "weekday": "周一", "icon": "partly_cloudy", "condition": "多云", "temp_min": 7, "temp_max": 15, "alert": False},
                {"day_label": "明天", "weekday": "周二", "icon": "sun", "condition": "晴", "temp_min": 6, "temp_max": 16, "alert": False},
                {"day_label": "后天", "weekday": "周三", "icon": "rain", "condition": "小雨", "temp_min": 9, "temp_max": 13, "alert": True},
            ],
            "tip": "温差 8°C 注意保暖 · 周三带伞",
        }
        img = render_template("calendar_weather", {"calendar": cal, "weather": wx, "updated_at": "14:20"})
        _assert_valid_portrait_4color(self, img)

    def test_ai_quota_renders_strict_4color_across_account_counts(self) -> None:
        sample_acc = lambda n, p: {
            "name": n,
            "plan": p,
            "windows": [
                {"name": "5h", "used_pct": 62, "time_pct": 50, "pace": 1.24, "reset_in": "2h30m后重置"},
                {"name": "周", "used_pct": 38, "time_pct": 50, "pace": 0.76, "reset_in": "3天12h后重置"},
            ],
        }
        for count in (0, 1, 2, 3, 4):
            accs = [sample_acc(f"Account {i}", "ENTERPRISE PRO MAX" if i == 3 else "PRO") for i in range(count)]
            img = render_template("ai_quota", {"accounts": accs, "updated_at": "14:20"})
            _assert_valid_portrait_4color(self, img)

        # Single-window detail row + two-window header compact note must both render strict 4-color
        detail_accs = [
            {
                "name": "Agent Plan",
                "plan": "ENTERPRISE",
                "detail": {
                    "tag": "USD",
                    "left": "已用 $0.11 / $677.42",
                    "right": "剩 $677.31",
                    "compact": "$0.11/$677.42",
                },
                "windows": [
                    {"name": "月", "used_pct": 0.0, "time_pct": 95.7, "pace": 0.0, "reset_in": "1天7h后重置"},
                ],
            },
            {
                "name": "Agent Plan 2W",
                "plan": "ENTERPRISE",
                "detail": {"tag": "USD", "left": "已用 $12.34 / $677.42", "compact": "$12.34/$677.42"},
                "windows": [
                    {"name": "月", "used_pct": 1.8, "time_pct": 50.0, "pace": 0.04, "reset_in": "15天后重置"},
                    {"name": "加量", "used_pct": 10.0, "time_pct": None, "pace": 0.1, "reset_in": "剩$90.00"},
                ],
            },
        ]
        img_detail = render_template("ai_quota", {"accounts": detail_accs, "updated_at": "16:14"})
        _assert_valid_portrait_4color(self, img_detail)

    def test_calendar_weather_extreme_aqi_and_negative_temps_strict_4color(self) -> None:
        cal = build_calendar_payload(date(2026, 1, 15), allow_network=False, days_by_year={2026: []})
        wx = {
            "city": "呼和浩特",
            "condition": "小到中雪",
            "icon": "snow",
            "temp": -22,
            "feels_like": -29,
            "humidity": 65,
            "wind": "西北 5级",
            "aqi": 245,
            "aqi_category": "重污",
            "forecast": [
                {"day_label": "今天", "weekday": "周四", "icon": "snow", "condition": "小到中雪", "temp_min": -25, "temp_max": -15, "alert": True},
                {"day_label": "明天", "weekday": "周五", "icon": "cloudy", "condition": "多云转晴", "temp_min": -24, "temp_max": -13, "alert": False},
                {"day_label": "后天", "weekday": "周六", "icon": "sun", "condition": "晴", "temp_min": -18, "temp_max": -9, "alert": False},
            ],
            "tip": "今日有雪防滑 · AQI 245 注意防护",
        }
        img = render_template("calendar_weather", {"calendar": cal, "weather": wx, "updated_at": "08:05"})
        _assert_valid_portrait_4color(self, img)


class TestCarouselSchedulerAndLaunchd(unittest.TestCase):
    def test_carousel_tick_rotation_pin_and_stale_cache_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            cfg_p, script_p = init_office_config(td_p / "config.toml", city="上海")
            self.assertTrue(cfg_p.is_file())
            self.assertTrue(script_p.is_file())
            cfg_text = cfg_p.read_text(encoding="utf-8")
            self.assertNotIn("active_hours", cfg_text)
            self.assertNotIn("orca", cfg_text)

            state_p = td_p / "state.json"
            cache_dir = td_p / "cache"
            lock_p = td_p / "push.lock"
            mock_cli = _FakeClient()

            wx_calls = {"n": 0}
            def fake_wx(city: str):
                wx_calls["n"] += 1
                if wx_calls["n"] == 1:
                    return {
                        "city": city, "condition": "晴", "icon": "sun",
                        "temp": 12, "feels_like": 11, "humidity": 45,
                        "wind": "北风 2级", "aqi": 30, "aqi_category": "优",
                        "forecast": [], "tip": "天气舒适",
                    }
                return None

            ai_calls = {"n": 0}
            def fake_ai(accounts_cfg, **_kw):
                ai_calls["n"] += 1
                return {
                    "accounts": [
                        {
                            "name": "Antigravity", "plan": "PRO",
                            "windows": [{"name": "5h", "used_pct": 20, "time_pct": 40, "pace": 0.5, "reset_in": "3h后重置"}],
                        }
                    ],
                    "updated_at": "10:00",
                }

            t0 = datetime(2026, 12, 28, 23, 0, 0).timestamp()  # Late night still rotates (no work-hours gate)

            r1 = run_carousel_tick(
                cfg_p, state_path=state_p, cache_dir=cache_dir, lock_file=lock_p,
                now_ts=t0, client_factory=lambda: mock_cli,
                weather_fetcher=fake_wx, ai_quota_fetcher=fake_ai,
            )
            self.assertEqual(r1["action"], "pushed")
            self.assertEqual(r1["page_id"], "calendar")
            self.assertEqual(wx_calls["n"], 1)

            # < 10m duration stays on calendar, hits weather cache + firmware tag dedup -> skipped
            r2 = run_carousel_tick(
                cfg_p, state_path=state_p, cache_dir=cache_dir, lock_file=lock_p,
                now_ts=t0 + 300, client_factory=lambda: mock_cli,
                weather_fetcher=fake_wx, ai_quota_fetcher=fake_ai,
            )
            self.assertEqual(r2["action"], "skipped")
            self.assertEqual(r2["page_id"], "calendar")
            self.assertEqual(wx_calls["n"], 1)

            # >= 10m rotates to ai
            r3 = run_carousel_tick(
                cfg_p, state_path=state_p, cache_dir=cache_dir, lock_file=lock_p,
                now_ts=t0 + 660, client_factory=lambda: mock_cli,
                weather_fetcher=fake_wx, ai_quota_fetcher=fake_ai,
            )
            self.assertEqual(r3["action"], "pushed")
            self.assertEqual(r3["page_id"], "ai")
            self.assertEqual(ai_calls["n"], 1)

            # Pin `ai` for 30m: stays on `ai`
            run_carousel_tick(
                cfg_p, state_path=state_p, cache_dir=cache_dir, lock_file=lock_p,
                target_page_id="ai", pin_sec=1800,
                now_ts=t0 + 700, client_factory=lambda: mock_cli,
                weather_fetcher=fake_wx, ai_quota_fetcher=fake_ai,
            )
            r_during_pin = run_carousel_tick(
                cfg_p, state_path=state_p, cache_dir=cache_dir, lock_file=lock_p,
                now_ts=t0 + 1600, client_factory=lambda: mock_cli,
                weather_fetcher=fake_wx, ai_quota_fetcher=fake_ai,
            )
            self.assertEqual(r_during_pin["page_id"], "ai")

            # After weather TTL expires, transient failure falls back to stale cache
            r_stale = run_carousel_tick(
                cfg_p, state_path=state_p, cache_dir=cache_dir, lock_file=lock_p,
                advance=True, now_ts=t0 + 3600, client_factory=lambda: mock_cli,
                weather_fetcher=fake_wx, ai_quota_fetcher=fake_ai,
            )
            self.assertEqual(r_stale["page_id"], "calendar")
            self.assertEqual(r_stale["action"], "pushed")
            self.assertEqual(wx_calls["n"], 2)

    def test_start_service_and_6group_cli_commands(self) -> None:
        import io
        from contextlib import redirect_stdout
        from moink_cli import cli as cli_mod

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            cfg_p = td_p / "config.toml"
            plist_p = td_p / "com.moink.desk.plist"

            # 1. `moink page init` + `moink page ls --json`
            out_init = io.StringIO()
            with redirect_stdout(out_init):
                rc = cli_mod.main(["page", "init", "-c", str(cfg_p), "--city", "上海"])
            self.assertEqual(rc, 0)
            self.assertTrue(cfg_p.is_file())

            out_ls = io.StringIO()
            with redirect_stdout(out_ls):
                rc = cli_mod.main(["page", "ls", "-c", str(cfg_p), "--json"])
            self.assertEqual(rc, 0)
            doc = json.loads(out_ls.getvalue())
            self.assertEqual([p["id"] for p in doc["pages"]], ["calendar", "ai"])

            # 2. `moink push image <file> --dry-run`
            img_f = td_p / "sample.png"
            Image.new("RGB", (100, 140), RGB_YELLOW).save(img_f)
            out_img = io.StringIO()
            with redirect_stdout(out_img):
                rc = cli_mod.main(["push", "image", str(img_f), "--dry-run"])
            self.assertEqual(rc, 0)
            self.assertIn("106000", out_img.getvalue())

            # 3. `start_service` generates `moink_cli push --config ...` plist
            def fake_run(cmd, **_kw):
                if cmd[1] == "bootout":
                    return subprocess.CompletedProcess(cmd, 3, "", "Could not find service")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch("moink_cli.daemon.service_plist_path", return_value=plist_p), \
                 mock.patch("moink_cli.daemon.subprocess.run", side_effect=fake_run):
                out = start_service(
                    config_path=str(cfg_p), interval_s=300, via="auto", keepalive=True, log_dir=td_p
                )

            self.assertEqual(out, plist_p)
            data = plistlib.loads(plist_p.read_bytes())
            self.assertEqual(data["Label"], "com.moink.desk")
            self.assertIn("moink_cli", data["ProgramArguments"])
            self.assertIn("push", data["ProgramArguments"])
            self.assertIn("--config", data["ProgramArguments"])
            self.assertNotIn("--no-keepalive", data["ProgramArguments"])
            self.assertNotIn("Orca.app", data["EnvironmentVariables"]["PATH"])
            self.assertIn(".local/bin", data["EnvironmentVariables"]["PATH"])
            self.assertEqual(data["StartInterval"], 300)

    def test_init_empty_city_config_validation_and_preview_panel(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from moink_cli import cli as cli_mod

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # Empty city must stay "" for IP geolocation, not revert to "上海"
            cfg_empty, _ = init_office_config(td_p / "empty_city.toml", city="")
            loaded_empty = load_config(cfg_empty)
            self.assertEqual(loaded_empty["weather"]["city"], "")

            # Escaped characters in city produce valid TOML
            cfg_esc, _ = init_office_config(td_p / "esc.toml", city='Test\\City"1')
            loaded_esc = load_config(cfg_esc)
            self.assertEqual(loaded_esc["weather"]["city"], 'Test\\City"1')

            # Boolean duration rejected
            with self.assertRaises(ValueError):
                parse_duration_seconds(True)

            # Invalid template / panel / tick_interval rejected by load_config
            for name, bad_toml in (
                ("bad_tpl.toml", '[[pages]]\nid = "x"\ntemplate = "nope"\n'),
                ("bad_panel.toml", '[display]\npanel = "A9"\n[[pages]]\nid = "x"\ntemplate = "ai_quota"\n'),
                ("bad_tick.toml", '[schedule]\ntick_interval = "off"\n[[pages]]\nid = "x"\ntemplate = "ai_quota"\n'),
                ("dup_id.toml", '[[pages]]\nid = "a"\ntemplate = "ai_quota"\n[[pages]]\nid = "a"\ntemplate = "calendar_weather"\n'),
            ):
                p = td_p / name
                p.write_text(bad_toml, encoding="utf-8")
                with self.assertRaises(ValueError, msg=name):
                    load_config(p)

            # `moink page preview --save-bin` honors [display].panel = "A0"
            cfg_a0 = td_p / "a0.toml"
            cfg_a0.write_text(
                '[display]\npanel = "A0"\n[[pages]]\nid = "ai"\ntemplate = "ai_quota"\n',
                encoding="utf-8",
            )
            out_dir = td_p / "prev"
            state_p = td_p / "state.json"
            with mock.patch.object(cli_mod, "DEFAULT_STATE_PATH", state_p), \
                 mock.patch("moink_cli.carousel.collect_ai_quota", return_value={"accounts": [], "updated_at": "10:00"}), \
                 redirect_stdout(io.StringIO()):
                rc = cli_mod.main(["page", "preview", "-c", str(cfg_a0), "--out-dir", str(out_dir), "--save-bin"])
            self.assertEqual(rc, 0)
            hdr = parse_frame_header((out_dir / "preview_ai.bin").read_bytes()[:FRAME_HDR_LEN])
            self.assertEqual(hdr["panel"], PANEL_A0)

            # Reject `--interval off` and `--pin off`
            with redirect_stderr(io.StringIO()):
                self.assertEqual(cli_mod.main(["service", "start", "-c", str(cfg_a0), "--interval", "off"]), 1)
                self.assertEqual(cli_mod.main(["push", "ai", "-c", str(cfg_a0), "--pin", "off"]), 1)

    def test_ai_quota_partial_stale_fallback_config_invalidation_and_calendar_key_pruning(self) -> None:
        cfg = {
            "calendar": {"ttl": "1h"},
            "weather": {"city": "上海", "ttl": "30m"},
            "ai_quota": {
                "ttl": "5m",
                "accounts": [
                    {"name": "Antigravity", "plan": "PRO", "source": "agy", "show_unavailable": True},
                    {"name": "Codex", "plan": "PLUS", "source": "codex", "show_unavailable": True},
                ],
            },
            "pages": [
                {"id": "calendar", "template": "calendar_weather", "duration": "10m"},
                {"id": "ai", "template": "ai_quota", "duration": "10m"},
            ],
        }
        state: dict = {
            "current_index": 0,
            "last_switch_ts": 0.0,
            "source_cache": {"calendar:2025-01-01": {"fetched_at": 1.0, "data": {}}},
        }
        t0 = datetime(2026, 12, 28, 10, 0, 0).timestamp()

        # Calendar uses single key and prunes legacy `calendar:*` keys
        collect_page_data(
            cfg, cfg["pages"][0], state, now_ts=t0, allow_network=False, weather_fetcher=lambda _c: None
        )
        self.assertIn("calendar", state["source_cache"])
        self.assertNotIn("calendar:2025-01-01", state["source_cache"])
        collect_page_data(
            cfg, cfg["pages"][0], state, now_ts=t0 + 86400, allow_network=False, weather_fetcher=lambda _c: None
        )
        cal_keys = [k for k in state["source_cache"] if k.startswith("calendar")]
        self.assertEqual(cal_keys, ["calendar"])

        # AI quota: 1) both healthy
        call_n = {"n": 0}
        def fake_ai(_accts, **_kw):
            call_n["n"] += 1
            if call_n["n"] == 1:
                return {
                    "accounts": [
                        {"name": "Antigravity", "plan": "PRO", "status": "ok", "windows": [{"name": "5h", "used_pct": 20, "pace": 0.4}]},
                        {"name": "Codex", "plan": "PLUS", "status": "ok", "windows": [{"name": "5h", "used_pct": 30, "pace": 0.6}]},
                    ],
                    "updated_at": "10:00",
                }
            if call_n["n"] == 2:
                # Partial failure: Antigravity unavailable, Codex fresh
                return {
                    "accounts": [
                        {"name": "Antigravity", "plan": "PRO", "status": "unavailable", "windows": []},
                        {"name": "Codex", "plan": "PLUS", "status": "ok", "windows": [{"name": "5h", "used_pct": 45, "pace": 0.9}]},
                    ],
                    "updated_at": "10:06",
                }
            if call_n["n"] == 3:
                # Total failure with show_unavailable=True -> must preserve stale healthy data & updated_at
                return {
                    "accounts": [
                        {"name": "Antigravity", "plan": "PRO", "status": "unavailable", "windows": []},
                        {"name": "Codex", "plan": "PLUS", "status": "unavailable", "windows": []},
                    ],
                    "updated_at": "10:12",
                }
            # After config edit (3rd account added)
            return {
                "accounts": [
                    {"name": "Antigravity", "plan": "PRO", "status": "ok", "windows": [{"name": "5h", "used_pct": 25, "pace": 0.5}]},
                    {"name": "Codex", "plan": "PLUS", "status": "ok", "windows": [{"name": "5h", "used_pct": 50, "pace": 1.0}]},
                    {"name": "公司", "plan": "企业版", "status": "ok", "windows": [{"name": "周", "used_pct": 10, "pace": 0.2}]},
                ],
                "updated_at": "10:13",
            }

        _, p1, _ = collect_page_data(cfg, cfg["pages"][1], state, now_ts=t0, ai_quota_fetcher=fake_ai)
        self.assertEqual([a["name"] for a in p1["accounts"]], ["Antigravity", "Codex"])

        _, p2, _ = collect_page_data(cfg, cfg["pages"][1], state, now_ts=t0 + 360, ai_quota_fetcher=fake_ai)
        self.assertEqual([a["name"] for a in p2["accounts"]], ["Antigravity", "Codex"])
        self.assertEqual(p2["accounts"][0]["windows"][0]["used_pct"], 20)  # stale fallback kept!
        self.assertEqual(p2["accounts"][1]["windows"][0]["used_pct"], 45)  # fresh updated!

        _, p3, _ = collect_page_data(cfg, cfg["pages"][1], state, now_ts=t0 + 720, ai_quota_fetcher=fake_ai)
        self.assertEqual(p3["updated_at"], "10:06")
        self.assertEqual(p3["accounts"][0]["windows"][0]["used_pct"], 20)
        self.assertEqual(p3["accounts"][1]["windows"][0]["used_pct"], 45)

        # Editing enabled accounts invalidates TTL cache immediately (only 60s later!)
        cfg["ai_quota"]["accounts"].append({"name": "公司", "plan": "企业版", "source": "static"})
        _, p4, _ = collect_page_data(cfg, cfg["pages"][1], state, now_ts=t0 + 780, ai_quota_fetcher=fake_ai)
        self.assertEqual([a["name"] for a in p4["accounts"]], ["Antigravity", "Codex", "公司"])

    def test_lock_short_circuits_fetch_and_merge_preserves_pin_and_legacy_service_warn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            cfg_p, _ = init_office_config(td_p / "config.toml", city="上海")
            state_p = td_p / "state.json"
            lock_p = td_p / "push.lock"

            # 1. Holding push_instance_lock prevents run_carousel_tick from fetching or mutating state
            wx_called = {"n": 0}
            def should_not_run(_city: str):
                wx_called["n"] += 1
                return None

            with push_instance_lock(lock_p):
                with self.assertRaises(MoinkBusyError):
                    run_carousel_tick(
                        cfg_p,
                        state_path=state_p,
                        lock_file=lock_p,
                        client_factory=_FakeClient,
                        weather_fetcher=should_not_run,
                    )
            self.assertEqual(wx_called["n"], 0)

            # 2. merge_source_cache preserves concurrent pin & cursor written to disk
            save_state(
                {"current_index": 1, "last_switch_ts": 500.0, "pinned_page": "ai", "pin_until_ts": 2300.0, "source_cache": {}},
                state_p,
            )
            stale_preview_state = {
                "current_index": 0,
                "last_switch_ts": 0.0,
                "source_cache": {"weather:上海": {"fetched_at": 600.0, "data": {"temp": 15}}},
            }
            merge_source_cache(stale_preview_state, state_p)
            after = load_state(state_p)
            self.assertEqual(after["current_index"], 1)
            self.assertEqual(after["pinned_page"], "ai")
            self.assertEqual(after["source_cache"]["weather:上海"]["data"]["temp"], 15)

            # 3. Legacy v0.2.0 plist (--skip-unchanged + agent.err.log) is flagged and its real log is read
            legacy_err = td_p / "agent.err.log"
            legacy_err.write_text("moink: error: unrecognized arguments: --skip-unchanged\n", encoding="utf-8")
            pf = td_p / "com.moink.desk.plist"
            pf.write_bytes(
                plistlib.dumps(
                    {
                        "Label": "com.moink.desk",
                        "StartInterval": 120,
                        "ProgramArguments": ["python", "-m", "moink_push", "push", "--skip-unchanged"],
                        "StandardOutPath": str(td_p / "agent.log"),
                        "StandardErrorPath": str(legacy_err),
                    }
                )
            )
            ok_print = subprocess.CompletedProcess(["launchctl"], 0, stdout="", stderr="")
            with mock.patch("moink_cli.daemon.subprocess.run", return_value=ok_print):
                st = get_service_status(plist_file=pf)
                chk = check_service(plist_file=pf)
            self.assertTrue(st["legacy_args"])
            self.assertEqual(st["log_err"], str(legacy_err))
            self.assertTrue(any("--skip-unchanged" in ln for ln in st["recent_err"]))
            self.assertEqual(chk.status, "warn")
            self.assertIn("旧版", chk.summary)

            log_path, log_lines = read_service_logs(err=True, plist_file=pf)
            self.assertEqual(log_path, legacy_err)
            self.assertTrue(any("--skip-unchanged" in ln for ln in log_lines))

            # 4. Leftover com.moink.usbpush.plist is warned when com.moink.desk.plist is absent, and auto-cleaned on start_service
            pf.unlink()
            old_pf = td_p / "com.moink.usbpush.plist"
            old_pf.write_bytes(plistlib.dumps({"Label": "com.moink.usbpush", "StartInterval": 120, "ProgramArguments": []}))
            chk_old = check_service(plist_file=pf)
            self.assertEqual(chk_old.status, "warn")
            self.assertIn("旧版", chk_old.summary)

            def fake_launchctl(cmd, **_kw):
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch("moink_cli.daemon.service_plist_path", return_value=pf), \
                 mock.patch("moink_cli.daemon.subprocess.run", side_effect=fake_launchctl):
                start_service(config_path=str(cfg_p), interval_s=300, log_dir=td_p)
            self.assertFalse(old_pf.exists())
            self.assertTrue(pf.exists())


if __name__ == "__main__":
    unittest.main()
