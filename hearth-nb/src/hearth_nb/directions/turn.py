"""Deterministic travel-time and nearby turns (HEA-93)."""

from __future__ import annotations

from pathlib import Path

from hearth_nb.directions.runtime import (
    SEARCH_NEARBY_TOOL_NAME,
    TRAVEL_TIME_TOOL_NAME,
    nb_directions_enabled,
    parse_nearby_request,
    parse_travel_from_user,
    run_search_nearby,
    run_travel_time,
    user_message_requests_travel_directions,
    validate_search_nearby_args,
    validate_travel_time_args,
)


def handle_directions_turn(user_text: str, *, data_dir: Path) -> tuple[str | None, str | None]:
    """Run a fixed travel/nearby path, or (None, None) when this turn is not directions."""
    del data_dir  # home address and provider state come from HEARTH_DATA_DIR / fixtures
    if not nb_directions_enabled():
        return None, None
    stripped = (user_text or "").strip()
    if not stripped or not user_message_requests_travel_directions(stripped):
        return None, None
    nearby_cat = parse_nearby_request(stripped)
    if nearby_cat:
        try:
            cat = validate_search_nearby_args(category=nearby_cat)
        except ValueError:
            return None, None
        return run_search_nearby(category=cat), SEARCH_NEARBY_TOOL_NAME
    parsed = parse_travel_from_user(stripped)
    if not parsed:
        return None, None
    dest, mode, depart = parsed
    try:
        dest, origin, mode, depart = validate_travel_time_args(
            destination=dest,
            origin=None,
            mode=mode,
            depart_at=depart,
        )
    except ValueError:
        return None, None
    return (
        run_travel_time(destination=dest, origin=origin, mode=mode, depart_at=depart),
        TRAVEL_TIME_TOOL_NAME,
    )