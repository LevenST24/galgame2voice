"""「天气」: tells the character what falls on the stage, so that both see the same (adv/stage_weather.js)."""

from __future__ import annotations

import json
from typing import Any

_WEATHERS = {
    "rain": "外面正在下雨",
    "snow": "外面正在下雪",
    "petals": "外面樱花盛开，花瓣正随风飘落",
    "fireflies": "外面有许多萤火虫，正一闪一闪地飞",
}


def build_weather_hint(session: Any | None) -> str | None:
    try:
        settings = json.loads(getattr(session, "settings_json", None) or "{}")
    except (TypeError, ValueError):
        return None
    chosen = settings.get("advWeather") if isinstance(settings, dict) else None
    scene = _WEATHERS.get(chosen) if isinstance(chosen, str) else None
    if scene is None:
        return None
    return f"【天气】{scene}。说话和动作要符合这样的天气；在室内时是窗外的景象。合适的时候自然带到就好，不要每次都提。"


__all__ = ["build_weather_hint"]
