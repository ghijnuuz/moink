"""Pluggable data providers for MoInk multi-content rotation."""

from __future__ import annotations

from .ai_quota import collect_ai_quota, format_reset_in
from .weather import build_weather_tip, fetch_weather

__all__ = [
    "build_weather_tip",
    "collect_ai_quota",
    "fetch_weather",
    "format_reset_in",
]
