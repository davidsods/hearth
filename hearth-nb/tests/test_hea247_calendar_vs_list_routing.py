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
        "what's on Sam's list tomorrow",
        "what's on our shopping list",
        "what's on our grocery list for today",
        "what's on my groceries? I'm shopping today",
        "what's on my groceries? I'm shopping tomorrow",
        "what's on their list tomorrow",
        "what's on his list tomorrow",
        "what's on her list tomorrow",
        "what's on this list tomorrow",
        "what's on that list tomorrow",
        "what’s on Sam’s list tomorrow",
        "what do I have on my grocery list for tomorrow",
        "anything on my list for tomorrow",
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
        "list of my meetings tomorrow",
        "give me the list of my meetings tomorrow",
        "free Friday to go over the guest list?",
        "am I free Friday to go over the guest list?",
        "anything at 3pm about the price list?",
        "what's on Dec 12",
        "what's on the 15th",
        "what's on at noon",
        "Am I free Friday to work on the guest list?",
        "What's on Dec. 12?",
        "What's on Jan. 5?",
        "What's on Sept. 3?",
        "What's on next month?",
        "what’s on tomorrow?",
    ],
)
def test_calendar_questions_route_to_calendar_read(text: str) -> None:
    assert classify_turn_intent(text) == TurnIntent.CALENDAR_READ


def test_todo_lists_route_to_list_tools_not_calendar() -> None:
    from hearth_nb.intent_router import build_turn_route

    for text in ("my to-do list", "what's on my todo list", "what's on my to-do list"):
        intent = classify_turn_intent(text)
        assert intent == TurnIntent.NAMED_LIST, text
        allow = build_turn_route(text, intent).tool_allowlist
        assert allow is not None
        assert "read_list" in allow
        assert "list_calendar_events" not in allow


def test_meeting_lists_stay_on_calendar_not_lists() -> None:
    from hearth_nb.intent_router import build_turn_route

    for text in ("list of meetings", "list my meetings today"):
        intent = classify_turn_intent(text)
        assert intent == TurnIntent.CALENDAR_READ, text
        allow = build_turn_route(text, intent).tool_allowlist
        assert allow is not None
        assert "list_calendar_events" in allow
        assert "read_list" not in allow


def test_free_check_does_not_cross_sentences() -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from hearth_nb.calendar_read import parse_calendar_query, user_message_requests_calendar_read

    ref = datetime(2026, 6, 4, tzinfo=ZoneInfo("UTC"))
    mixed = (
        "What's on my grocery list? Am I free tomorrow?",
        "Add milk to my to-do list. Am I free Friday?",
        "my to-do list. Am I free tomorrow?",
    )
    for text in mixed:
        assert user_message_requests_calendar_read(text) is False, text
        assert classify_turn_intent(text) == TurnIntent.NAMED_LIST, text
        assert parse_calendar_query(text, tz_name="UTC", reference_utc=ref).free_check is False

    same = "Am I free Friday to go over the guest list?"
    assert user_message_requests_calendar_read(same) is True
    assert classify_turn_intent(same) == TurnIntent.CALENDAR_READ
    assert parse_calendar_query(same, tz_name="UTC", reference_utc=ref).free_check is True
