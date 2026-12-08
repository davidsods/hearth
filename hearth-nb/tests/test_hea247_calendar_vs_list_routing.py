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


def _route(text: str) -> tuple[TurnIntent, frozenset[str]]:
    from hearth_nb.intent_router import build_turn_route

    intent = classify_turn_intent(text)
    allow = build_turn_route(text, intent).tool_allowlist
    return intent, allow or frozenset()


@pytest.mark.parametrize(
    "text",
    [
        "what's on this month",
        "what's on in December",
        "what's on for the day",
        "what's on for the rest of the day",
        "what's on at 3",
        "what's on at 3:00",
        "what's on at midnight",
        "what's on at night",
        "what's on right now",
        "what's on later",
        "what's on my weekly standup",
        "what's on my plate",
        "What's on for Dr. Lee tomorrow?",
        "What's on for Dr. Kim at 3pm?",
        "What's on at Acme Inc. today?",
        "list the meetings",
        "list all my meetings",
        "list of today's meetings",
        "list today's events",
        "please list the meetings for tomorrow",
        "what's on today before shopping",
        "what's on tomorrow after groceries",
        "what's on my schedule tomorrow after groceries",
        "what's on my plate today, then shopping",
        "what's on my weekly standup before the grocery run",
        "what's on Friday night packing for the trip",
        "what's on at 3, then grocery shopping",
        "what's on today please list the highlights",
        "What's on for Capt. Reed tomorrow?",
        "list this week's meetings",
        "list upcoming meetings",
        "list me the meetings",
        "list out the meetings",
        "show my meetings today",
        "show the meetings",
        "What's on at No. 5 Bistro today?",
        "What's on in Apt. 4 tomorrow?",
        "What's on in room No. 12 tomorrow?",
        "I'm at gate 12. What's on tomorrow?",
    ],
)
def test_agenda_and_meeting_phrases_route_to_calendar(text: str) -> None:
    intent, allow = _route(text)
    assert intent == TurnIntent.CALENDAR_READ, text
    assert "list_calendar_events" in allow
    assert "read_list" not in allow
    assert "clear_list" not in allow


@pytest.mark.parametrize(
    ("text", "tool"),
    [
        ("what's on my groceries today", "read_list"),
        ("what's on my groceries? Am I free tomorrow?", "read_list"),
        ("Add milk to my groceries. Am I free tomorrow?", "add_to_list"),
        ("Show my groceries. Am I free tomorrow?", "read_list"),
        ("my to-dos", "read_list"),
    ],
)
def test_list_subjects_stay_lists_when_a_day_or_free_check_is_separate(text: str, tool: str) -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from hearth_nb.calendar_read import parse_calendar_query, user_message_requests_calendar_read

    intent, allow = _route(text)
    assert user_message_requests_calendar_read(text) is False, text
    assert intent == TurnIntent.NAMED_LIST, text
    assert tool in allow
    assert "list_calendar_events" not in allow
    ref = datetime(2026, 6, 4, tzinfo=ZoneInfo("UTC"))
    assert parse_calendar_query(text, tz_name="UTC", reference_utc=ref).free_check is False


@pytest.mark.parametrize(
    ("text", "tool"),
    [
        ("Show my groceries, am I free tomorrow?", "read_list"),
        ("Add milk to my grocery list, am I free tomorrow?", "add_to_list"),
        ("Remove eggs from the shopping list, am I free today?", "remove_from_list"),
        ("Clear my groceries, am I free Friday?", "clear_list"),
    ],
)
def test_list_and_free_in_same_sentence_stays_named_list_with_free_check(
    text: str, tool: str
) -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from hearth_nb.calendar_read import parse_calendar_query, user_message_requests_calendar_read

    intent, allow = _route(text)
    ref = datetime(2026, 6, 4, tzinfo=ZoneInfo("UTC"))
    assert user_message_requests_calendar_read(text) is False, text
    assert intent == TurnIntent.NAMED_LIST, text
    assert tool in allow
    assert "list_calendar_events" not in allow
    assert parse_calendar_query(text, tz_name="UTC", reference_utc=ref).free_check is True


@pytest.mark.parametrize(
    "text",
    [
        "anything on my list",
        "what do I have on my list",
        "what's left on the shopping list",
        "my groceries",
        "my to-do",
        "my shopping list",
    ],
)
def test_on_list_and_bare_reads_allow_read_list_only(text: str) -> None:
    from hearth_nb.lists.runtime import list_tool_allowlist

    intent, allow = _route(text)
    assert intent == TurnIntent.NAMED_LIST, text
    assert allow == frozenset({"read_list"}), text
    assert list_tool_allowlist(text) == frozenset({"read_list"})


@pytest.mark.parametrize(
    "text",
    [
        "Please clear my groceries list. Don't delete the eggs.",
        "Don't delete the eggs. Clear my grocery list.",
        "don't delete the eggs; clear my grocery list",
    ],
)
def test_clear_survives_negated_delete_in_other_clause(text: str) -> None:
    from hearth_nb.lists.runtime import list_tool_allowlist

    intent, allow = _route(text)
    assert intent == TurnIntent.NAMED_LIST, text
    assert "clear_list" in allow
    assert "clear_list" in list_tool_allowlist(text)


def test_calendar_whats_on_yields_empty_list_allowlist_not_read_list() -> None:
    from hearth_nb.lists.runtime import list_tool_allowlist

    assert list_tool_allowlist("what's on tomorrow?") == frozenset()


def test_negated_add_does_not_offer_add_to_list() -> None:
    from hearth_nb.lists.runtime import list_tool_allowlist, user_message_requests_list_action

    text = "don't add milk to my groceries"
    assert user_message_requests_list_action(text) is False
    assert "add_to_list" not in list_tool_allowlist(text)


def test_negated_delete_keeps_free_check_and_does_not_clear() -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from hearth_nb.calendar_read import parse_calendar_query
    from hearth_nb.lists.runtime import list_tool_allowlist, user_message_requests_list_action

    text = "don't delete that from the list. Am I free today?"
    intent, allow = _route(text)
    assert user_message_requests_list_action(text) is False
    assert intent == TurnIntent.CALENDAR_READ
    assert "list_calendar_events" in allow
    assert "clear_list" not in allow
    assert "clear_list" not in list_tool_allowlist(text)
    ref = datetime(2026, 6, 4, tzinfo=ZoneInfo("UTC"))
    assert parse_calendar_query(text, tz_name="UTC", reference_utc=ref).free_check is True
    positive = "delete my groceries list"
    assert classify_turn_intent(positive) == TurnIntent.NAMED_LIST
    assert "clear_list" in list_tool_allowlist(positive)
