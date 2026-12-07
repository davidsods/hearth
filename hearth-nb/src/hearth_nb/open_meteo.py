"""Open-Meteo forecast client (keyless; data CC-BY 4.0 via open-meteo.com).

Uses stdlib urllib only. Only numeric fields and local WMO code labels reach callers; string
fields from the API are discarded.
"""

from __future__ import annotations

import contextvars
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from hearth_nb.egress_hosts import WEATHER_API_HOSTS
from hearth_nb.egress_policy import to_thread_with_context, user_egress_tool

logger = logging.getLogger(__name__)

_GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
_HTTP_TIMEOUT_SEC = 12.0

# WMO weather interpretation codes (numeric enum -> short label). open-meteo.com/en/docs
_WMO_LABELS: dict[int, str] = {
    0: "clear",
    1: "mainly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "foggy",
    48: "depositing rime fog",
    51: "light drizzle",
    53: "moderate drizzle",
    55: "dense drizzle",
    61: "slight rain",
    63: "moderate rain",
    65: "heavy rain",
    71: "slight snow",
    73: "moderate snow",
    75: "heavy snow",
    80: "rain showers",
    81: "moderate rain showers",
    82: "violent rain showers",
    95: "thunderstorm",
}

_FetchJson = Callable[[str], dict[str, Any] | None]
_EVAL_FETCH: contextvars.ContextVar[_FetchJson | None] = contextvars.ContextVar(
    "hearth_nb_eval_open_meteo_fetch", default=None
)


def install_eval_open_meteo_transport(fetch_json: _FetchJson | None) -> None:
    _EVAL_FETCH.set(fetch_json)


def clear_eval_open_meteo_transport() -> None:
    install_eval_open_meteo_transport(None)


def _safe_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _safe_int(value: Any) -> int | None:
    num = _safe_number(value)
    if num is None:
        return None
    return int(round(num))


def _fetch_json_sync(url: str) -> dict[str, Any] | None:
    hook = _EVAL_FETCH.get()
    if hook is not None:
        return hook(url)
    req = urllib.request.Request(url, headers={"User-Agent": "hearth-nb/weather"})
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT_SEC) as resp:
            raw = resp.read()
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        logger.info("open-meteo fetch failed url=%s err=%s", url.split("?", 1)[0], exc)
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


async def _fetch_json(url: str) -> dict[str, Any] | None:
    with user_egress_tool("weather_lookup", declared_hosts=WEATHER_API_HOSTS):
        return await to_thread_with_context(_fetch_json_sync, url)


@dataclass(frozen=True)
class GeocodeCoords:
    latitude: float
    longitude: float


@dataclass(frozen=True)
class DailyForecast:
    high_f: int
    low_f: int
    weather_label: str


async def geocode_place(place_query: str) -> GeocodeCoords | None:
    name = (place_query or "").strip()
    if not name:
        return None
    params = urllib.parse.urlencode({"name": name, "count": "1", "language": "en", "format": "json"})
    data = await _fetch_json(f"{_GEOCODE_URL}?{params}")
    if not data:
        return None
    results = data.get("results")
    if not isinstance(results, list) or not results:
        return None
    row = results[0]
    if not isinstance(row, dict):
        return None
    lat = _safe_number(row.get("latitude"))
    lon = _safe_number(row.get("longitude"))
    if lat is None or lon is None:
        return None
    return GeocodeCoords(latitude=lat, longitude=lon)


def wmo_label(code: int | None) -> str:
    if code is None:
        return "unknown conditions"
    return _WMO_LABELS.get(code, "mixed conditions")


async def daily_forecast(
    coords: GeocodeCoords,
    *,
    day_index: int,
) -> DailyForecast | None:
    if day_index < 0:
        return None
    params = urllib.parse.urlencode(
        {
            "latitude": str(coords.latitude),
            "longitude": str(coords.longitude),
            "daily": "temperature_2m_max,temperature_2m_min,weathercode",
            "temperature_unit": "fahrenheit",
            "timezone": "auto",
            "forecast_days": str(max(day_index + 1, 2)),
        }
    )
    data = await _fetch_json(f"{_FORECAST_URL}?{params}")
    if not data:
        return None
    daily = data.get("daily")
    if not isinstance(daily, dict):
        return None
    highs = daily.get("temperature_2m_max")
    lows = daily.get("temperature_2m_min")
    codes = daily.get("weathercode")
    if not isinstance(highs, list) or not isinstance(lows, list) or not isinstance(codes, list):
        return None
    if day_index >= len(highs) or day_index >= len(lows) or day_index >= len(codes):
        return None
    high_f = _safe_int(highs[day_index])
    low_f = _safe_int(lows[day_index])
    code = _safe_int(codes[day_index])
    if high_f is None or low_f is None:
        return None
    return DailyForecast(high_f=high_f, low_f=low_f, weather_label=wmo_label(code))