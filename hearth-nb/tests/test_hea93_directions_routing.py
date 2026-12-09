"""Travel/directions intent routing (HEA-93)."""

import pytest

from hearth_nb.directions.runtime import (
    SEARCH_NEARBY_TOOL_NAME,
    TRAVEL_TIME_TOOL_NAME,
    parse_nearby_request,
    parse_travel_time_request,
    user_message_requests_travel_directions,
)
from hearth_nb.intent_router import TurnIntent, classify_turn_intent
from hearth_nb.turn_policy import route_turn


def test_flag_off_does_not_route_travel_phrasing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_DIRECTIONS_ENABLED", raising=False)
    phrase = "how long to drive to SFO?"
    assert classify_turn_intent(phrase) != TurnIntent.TRAVEL_DIRECTIONS
    assert not user_message_requests_travel_directions(phrase)


def test_routing_drive_to_sfo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_DIRECTIONS_ENABLED", "1")
    text = "how long to drive to SFO right now?"
    assert classify_turn_intent(text) == TurnIntent.TRAVEL_DIRECTIONS
    route = route_turn(text)
    assert route.tool_allowlist == frozenset({TRAVEL_TIME_TOOL_NAME})


def test_nearby_phrasing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_DIRECTIONS_ENABLED", "1")
    text = "how far is the nearest pharmacy"
    assert classify_turn_intent(text) == TurnIntent.TRAVEL_DIRECTIONS
    assert parse_nearby_request("pharmacy near me") == "pharmacy"
    assert route_turn(text).tool_allowlist == frozenset({SEARCH_NEARBY_TOOL_NAME})
