"""Deterministic weather and local-time replies for hearth-nb (HEA-85)."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass

from hearth_nb.local_time import try_local_time_reply
from hearth_nb.open_meteo import daily_forecast, geocode_place
from hearth_nb.place_names import expand_place_abbreviations, primary_place_label

logger = logging.getLogger(__name__)

HEARTH_NB_WEATHER_ENABLED_ENV = "HEARTH_NB_WEATHER_ENABLED"

_WEATHER_CUE = re.compile(r"\b(?:weather|forecast|temperature|temp)\b", re.IGNORECASE)
_DAY_TOMORROW = re.compile(r"\b(?:tomorrow|tmrw|tmw)\b", re.IGNORECASE)
_DAY_TODAY = re.compile(r"\b(?:today|tonight)\b", re.IGNORECASE)


@dataclass(frozen=True)
class WeatherTimeResult:
    reply: str
    ok: bool
    kind: str
    reason: str = "ok"


def nb_weather_enabled() -> bool:
    raw = os.environ.get(HEARTH_NB_WEATHER_ENABLED_ENV)
    if raw is None or not str(raw).strip():
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def user_message_requests_nb_weather_time(text: str) -> bool:
    """True for implicit weather/time questions that should not use general web search."""
    from hearth_nb.turn_policy import _WEB_RESEARCH_CUES

    stripped = text.strip()
    if not stripped:
        return False
    lowered = stripped.lower()
    if any(cue in lowered for cue in _WEB_RESEARCH_CUES):
        return False
    if try_local_time_reply(stripped, now=None) is not None:
        return True
    if _WEATHER_CUE.search(stripped):
        return True
    return False


def _forecast_day_label(text: str) -> tuple[int, str]:
    if _DAY_TOMORROW.search(text):
        return 1, "tomorrow"
    if _DAY_TODAY.search(text):
        return 0, "today"
    return 0, "today"


def _geocode_name(text: str) -> str | None:
    label = primary_place_label(text)
    if label:
        return label.split(",")[0].strip() or label
    expanded = expand_place_abbreviations(text)
    for m in re.finditer(r"\b(?:in|for)\s+([A-Za-z][\w\s.'-]{1,40})", expanded, re.IGNORECASE):
        chunk = m.group(1).strip()
        if chunk and not _DAY_TOMORROW.search(chunk):
            return chunk.split(",")[0].strip()
    return None


async def resolve_weather_time_turn(text: str) -> WeatherTimeResult:
    stripped = text.strip()
    local = try_local_time_reply(stripped, now=None)
    if local is not None:
        return WeatherTimeResult(reply=local.reply, ok=local.ok, kind="timezone", reason=local.reason)

    if not _WEATHER_CUE.search(stripped):
        return WeatherTimeResult(
            reply="I can't answer that weather or time question yet.",
            ok=False,
            kind="weather",
            reason="not_weather",
        )

    place_display = primary_place_label(stripped)
    if place_display is None:
        return WeatherTimeResult(
            reply="I couldn't tell which place you meant for the weather forecast.",
            ok=False,
            kind="weather",
            reason="missing_place",
        )

    geocode_query = _geocode_name(stripped)
    if not geocode_query:
        return WeatherTimeResult(
            reply="I couldn't tell which place you meant for the weather forecast.",
            ok=False,
            kind="weather",
            reason="missing_place",
        )

    coords = await geocode_place(geocode_query)
    if coords is None:
        return WeatherTimeResult(
            reply="I couldn't fetch the weather forecast right now.",
            ok=False,
            kind="weather",
            reason="geocode_failed",
        )

    day_index, day_word = _forecast_day_label(stripped)
    forecast = await daily_forecast(coords, day_index=day_index)
    if forecast is None:
        return WeatherTimeResult(
            reply="I couldn't fetch the weather forecast right now.",
            ok=False,
            kind="weather",
            reason="forecast_failed",
        )

    reply = (
        f"{place_display} weather {day_word}: {forecast.weather_label} with a high near "
        f"{forecast.high_f}F and a low of {forecast.low_f}F."
    )
    return WeatherTimeResult(reply=reply, ok=True, kind="weather")


async def apply_weather_time_early_reply(user_text: str) -> WeatherTimeResult | None:
    if not nb_weather_enabled():
        return None
    if not user_message_requests_nb_weather_time(user_text):
        return None
    result = await resolve_weather_time_turn(user_text)
    logger.info(
        "weather_time path kind=%s ok=%s reason=%s model_temperature=n/a",
        result.kind,
        result.ok,
        result.reason,
    )
    return result