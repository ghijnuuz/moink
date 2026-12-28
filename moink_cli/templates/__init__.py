"""Template registry for MoInk portrait 4-color office pages."""

from __future__ import annotations

from typing import Any, Callable, Dict

from PIL import Image

from .ai_quota import render_ai_quota_page
from .calendar_weather import render_calendar_weather_page

TemplateRenderer = Callable[..., Image.Image]

TEMPLATE_REGISTRY: Dict[str, TemplateRenderer] = {
    "calendar_weather": render_calendar_weather_page,
    "ai_quota": render_ai_quota_page,
}


def render_template(name: str, data: Dict[str, Any], options: Dict[str, Any] | None = None) -> Image.Image:
    key = (name or "").strip().lower()
    fn = TEMPLATE_REGISTRY.get(key)
    if fn is None:
        avail = ", ".join(sorted(TEMPLATE_REGISTRY))
        raise ValueError(f"未知页面模板 {name!r}，可用模板: {avail}")
    return fn(data, options=options or {})


__all__ = [
    "TEMPLATE_REGISTRY",
    "render_ai_quota_page",
    "render_calendar_weather_page",
    "render_template",
]
