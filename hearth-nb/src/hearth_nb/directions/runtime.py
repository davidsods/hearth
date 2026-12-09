"""Travel time and nearby search orchestration (HEA-93)."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path

from hearth_nb.directions.maps_link import apple_maps_directions_url, normalize_travel_mode
from hearth_nb.directions.providers import (
    MSG_MAPKIT_UNAVAILABLE,
    MSG_PROVIDER_FAILURE,
    MSG_UNKNOWN_PLACE,
    FakeDirectionsProvider,
    NearbyPlaceResult,
    TravelLegResult,
    active_directions_backend,
)
from hearth_nb.directions.providers import (
    reset_directions_backend_for_tests as _reset_provider_backend,
)
from hearth_nb.directions.providers import (
    set_directions_backend_for_tests as _set_provider_backend,
)
from hearth_nb.documents.sanitize import sanitize_document_text

logger = logging.getLogger(__name__)

HEARTH_NB_DIRECTIONS_ENABLED_ENV = "HEARTH_NB_DIRECTIONS_ENABLED"
TRAVEL_TIME_TOOL_NAME = "travel_time"
SEARCH_NEARBY_TOOL_NAME = "search_nearby"
DIRECTIONS_TOOL_NAMES = frozenset({TRAVEL_TIME_TOOL_NAME, SEARCH_NEARBY_TOOL_NAME})

HOME_ADDRESS_KEYS = ("home_address", "home", "address_home")

MSG_NEED_HOME = (
    "I don't have a saved home address yet. Save one as a preference (key home_address) and ask again."
)

_TRAVEL_DRIVE = re.compile(
    r"\bhow\s+long(?:\s+does\s+it\s+take)?\s+(?:to\s+)?(?:drive|get|walk|take\s+transit)\s+(?:to\s+)?(?P<dest>.+?)\??\s*$",
    re.IGNORECASE,
)
_TRAVEL_DRIVE_NOW = re.compile(
    r"\bhow\s+long\s+to\s+drive\s+to\s+(?P<dest>.+?)(?:\s+right\s+now)?\??\s*$",
    re.IGNORECASE,
)
_LEAVE_FOR = re.compile(
    r"\bwhen\s+should\s+i\s+leave\s+(?:for\s+)?(?P<dest>.+?)\??\s*$",
    re.IGNORECASE,
)
_NEARBY = re.compile(
    r"\b(?:(?:how\s+far\s+is\s+)?(?:the\s+)?nearest\s+)?(?P<cat>[a-z][a-z\s-]{2,40})\s+near\s+me\b",
    re.IGNORECASE,
)
_NEAREST = re.compile(
    r"\bhow\s+far\s+is\s+the\s+nearest\s+(?P<cat>[a-z][a-z\s-]{2,40})\b",
    re.IGNORECASE,
)

_REQUEST_CACHE: dict[tuple[str, ...], str] = {}


def nb_directions_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_DIRECTIONS_ENABLED_ENV)


def reset_directions_backend_for_tests() -> None:
    _reset_provider_backend()
    _REQUEST_CACHE.clear()


def set_directions_backend_for_tests(backend) -> None:
    _set_provider_backend(backend)
    _REQUEST_CACHE.clear()


def _sanitize_field(text: str | None) -> str | None:
    if text is None:
        return None
    cleaned = sanitize_document_text(str(text))
    return cleaned.strip() or None


def get_saved_home_address() -> str | None:
    from hearth_nb.document_memory import hearth_db_store

    data_dir = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
    store = hearth_db_store(data_dir)
    for key in HOME_ADDRESS_KEYS:
        fact = store.get_preference(key)
        if fact and fact.value.strip():
            return fact.value.strip()
    return None


def validate_travel_time_args(
    *,
    destination: str,
    origin: str | None,
    mode: str,
    depart_at: str | None,
) -> tuple[str, str | None, str, str | None]:
    dest = (destination or "").strip()
    if not dest or len(dest) > 200:
        raise ValueError("destination must be a short place name or address")
    cleaned_origin = (origin or "").strip() or None
    if cleaned_origin and len(cleaned_origin) > 200:
        raise ValueError("origin must be a short place name or address")
    try:
        canonical_mode = normalize_travel_mode(mode or "driving")
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    if canonical_mode not in {"driving", "walking", "transit"}:
        raise ValueError(f"unsupported mode {mode!r}")
    depart = (depart_at or "").strip() or None
    if depart and len(depart) > 80:
        raise ValueError("depart_at is too long")
    return dest, cleaned_origin, canonical_mode, depart


def validate_search_nearby_args(*, category: str) -> str:
    cat = " ".join((category or "").strip().lower().split())
    if not cat or len(cat) > 60:
        raise ValueError("category must name a place type (e.g. pharmacy)")
    if not re.fullmatch(r"[a-z0-9][a-z0-9\s\-]{0,58}[a-z0-9]?", cat):
        raise ValueError("category has invalid characters")
    return cat


def _trim_travel_destination(dest: str) -> str:
    cleaned = dest.strip(" ?.,!")
    lowered = cleaned.lower()
    for marker in (" for my ", " for the ", " for a ", " for "):
        idx = lowered.find(marker)
        if idx > 0:
            cleaned = cleaned[:idx].strip(" ?.,!")
            break
    return cleaned


def parse_travel_time_request(text: str) -> tuple[str, str] | None:
    stripped = text.strip()
    for pattern in (_TRAVEL_DRIVE_NOW, _TRAVEL_DRIVE, _LEAVE_FOR):
        match = pattern.search(stripped)
        if not match:
            continue
        dest = _trim_travel_destination(match.group("dest"))
        if dest and len(dest) <= 200:
            mode = "driving"
            lowered = stripped.lower()
            if "walk" in lowered:
                mode = "walking"
            elif "transit" in lowered:
                mode = "transit"
            return dest, mode
    return None


def parse_nearby_request(text: str) -> str | None:
    stripped = text.strip()
    for pattern in (_NEARBY, _NEAREST):
        match = pattern.search(stripped)
        if match:
            return " ".join(match.group("cat").strip().lower().split())
    return None


def user_message_requests_travel_directions(text: str) -> bool:
    if not nb_directions_enabled():
        return False
    stripped = text.strip()
    if not stripped:
        return False
    if parse_travel_time_request(stripped):
        return True
    if parse_nearby_request(stripped):
        return True
    lowered = stripped.lower()
    if "travel time" in lowered and " to " in lowered:
        return True
    return False


def parse_travel_from_user(text: str) -> tuple[str, str, str | None] | None:
    parsed = parse_travel_time_request(text)
    if parsed:
        dest, mode = parsed
        return dest, mode, None
    lowered = text.lower()
    if "travel time" in lowered and " to " in lowered:
        _, _, tail = lowered.partition(" to ")
        dest = tail.strip(" ?.,!")
        if dest:
            return dest, "driving", None
    return None


def _format_travel_reply(
    *,
    origin: str,
    destination: str,
    mode: str,
    result: TravelLegResult,
) -> str:
    if result.status == "unknown_place":
        return result.message or MSG_UNKNOWN_PLACE
    if result.status != "ok":
        return result.message or MSG_PROVIDER_FAILURE
    if result.eta_minutes is None:
        return MSG_PROVIDER_FAILURE
    maps_url = apple_maps_directions_url(destination=destination, origin=origin, mode=mode)
    label = result.place_label or destination
    summary = result.route_summary or "Route via Apple Maps"
    dist_part = ""
    if result.distance_miles is not None:
        dist_part = f", about {result.distance_miles:.1f} mi"
    return (
        f"About {result.eta_minutes} minutes{dist_part} to {_sanitize_field(label) or destination} "
        f"({summary}). Open in Maps: {maps_url}"
    )


def _format_nearby_reply(*, result: NearbyPlaceResult, category: str, origin: str) -> str:
    if result.status == "unknown_place":
        return result.message or MSG_UNKNOWN_PLACE
    if result.status != "ok" or not result.name:
        return result.message or MSG_PROVIDER_FAILURE
    maps_url = apple_maps_directions_url(destination=result.name, origin=origin, mode="driving")
    dist = result.distance_miles
    dist_txt = f"{dist:.1f} mi" if dist is not None else "nearby"
    summary = result.summary or dist_txt
    return (
        f"Nearest {category}: {_sanitize_field(result.name)} ({summary}). "
        f"Open in Maps: {maps_url}"
    )


def run_travel_time(
    *,
    destination: str,
    origin: str | None = None,
    mode: str = "driving",
    depart_at: str | None = None,
) -> str:
    dest, opt_origin, canonical_mode, depart = validate_travel_time_args(
        destination=destination,
        origin=origin,
        mode=mode,
        depart_at=depart_at,
    )
    resolved_origin = opt_origin or get_saved_home_address()
    if not resolved_origin:
        return MSG_NEED_HOME
    cache_key = ("travel", resolved_origin, dest, canonical_mode, depart or "")
    if cache_key in _REQUEST_CACHE:
        return _REQUEST_CACHE[cache_key]
    backend = active_directions_backend()
    try:
        result = backend.travel(
            origin=resolved_origin,
            destination=dest,
            mode=canonical_mode,
            depart_at=depart,
        )
    except OSError:
        logger.warning("travel_time status=mapkit_unreachable")
        result = TravelLegResult(status="error", message=MSG_MAPKIT_UNAVAILABLE)
    body = _format_travel_reply(
        origin=resolved_origin,
        destination=dest,
        mode=canonical_mode,
        result=result,
    )
    _REQUEST_CACHE[cache_key] = body
    logger.info(
        "travel_time tool=%s duration_ms=0 status=%s",
        TRAVEL_TIME_TOOL_NAME,
        result.status,
    )
    return body


def run_search_nearby(*, category: str, origin: str | None = None) -> str:
    cat = validate_search_nearby_args(category=category)
    resolved_origin = (origin or "").strip() or get_saved_home_address()
    if not resolved_origin:
        return MSG_NEED_HOME
    cache_key = ("nearby", resolved_origin, cat)
    if cache_key in _REQUEST_CACHE:
        return _REQUEST_CACHE[cache_key]
    backend = active_directions_backend()
    try:
        result = backend.nearby(category=cat, origin=resolved_origin)
    except OSError:
        logger.warning("search_nearby status=mapkit_unreachable")
        result = NearbyPlaceResult(status="error", message=MSG_MAPKIT_UNAVAILABLE)
    body = _format_nearby_reply(result=result, category=cat, origin=resolved_origin)
    _REQUEST_CACHE[cache_key] = body
    logger.info(
        "search_nearby tool=%s duration_ms=0 status=%s",
        SEARCH_NEARBY_TOOL_NAME,
        result.status,
    )
    return body


def wrap_directions_tool_body(body: str) -> str:
    from hearth_nb.web_content_sanitize import adopt_research_page_for_tool

    text = (body or "").strip()
    if not text:
        return body
    if text.startswith("TOOL_ERROR:"):
        return body
    if text.startswith("Travel") and "disabled" in text:
        return body
    for stable in (
        MSG_UNKNOWN_PLACE,
        MSG_NEED_HOME,
        MSG_MAPKIT_UNAVAILABLE,
        MSG_PROVIDER_FAILURE,
    ):
        if text == stable:
            return body
    if "Open in Maps:" not in text and "saved home address" in text:
        return body
    if "I'm not sure which place" in text:
        return body
    return adopt_research_page_for_tool("apple-maps-directions", text)


_OFF = f"Travel and directions are disabled ({HEARTH_NB_DIRECTIONS_ENABLED_ENV}=false)."