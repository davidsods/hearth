"""HEA-247: named-list questions must not route to calendar_read. Hermetic."""

from __future__ import annotations

import pytest

from hearth_nb.intent_router import TurnIntent, classify_turn_intent


@pytest.fixture(autouse=True)
def _flags_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_CALENDAR_READ_ENABLED", "true")
    monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", "true")


@pytest.mark.parametrize(
    "text",
    [
        "what's on my groceries list",
        "What is on my groceries list?",
        "what's on the shopping list",
        "what's on my groceries",
        "what's on my list for tomorrow",
        "what's on my groceries list for today",
        "what's on the packing list for Saturday morning",
    ],
)
def test_named_list_questions_route_to_lists(text: str) -> None:
    assert classify_turn_intent(text) == TurnIntent.NAMED_LIST


@pytest.mark.parametrize(
    "text",
    [
        "what's on my calendar tomorrow",
        "what's on my calendar",
        "what's on my work calendar?",
        "what's on tomorrow?",
        "what's on my plate today",
        "what is on my schedule Friday",
        "anything at 3pm today",
        "any meetings at 10:30 am?",
        "am I free Thursday afternoon?",
    ],
)
def test_calendar_questions_route_to_calendar_read(text: str) -> None:
    assert classify_turn_intent(text) == TurnIntent.CALENDAR_READ
