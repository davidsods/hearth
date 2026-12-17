"""HEA-249: "what do I have on <date>" reaches calendar_read.

On the Mac (gpt-oss:20b, parity efe54d4d) "What do I have on the 15th?" and "What do I have on
December 12 at noon?" routed to question_no_tools with no tools offered, and the model replied
"I don't see any events…" without reading the calendar.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from hearth_nb.calendar_read import parse_calendar_query, user_message_requests_calendar_read
from hearth_nb.intent_router import TurnIntent, classify_turn_intent

_REF = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)  # Sat Dec 12, 10:00 PT
_TZ = "America/Los_Angeles"


@pytest.fixture(autouse=True)
def _calendar_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_CALENDAR_READ_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", "1")


@pytest.mark.parametrize(
    "text",
    [
        "What do I have on the 15th?",
        "What do I have on December 12 at noon?",
        "What do I have on Friday?",
        "Do I have anything Friday at noon?",
        "Am I busy on Dec 12?",
        "Do I have any plans this weekend?",
        "what did i have on monday",
    ],
)
def test_routes_to_calendar_read(text: str) -> None:
    assert user_message_requests_calendar_read(text)
    assert classify_turn_intent(text) == TurnIntent.CALENDAR_READ


@pytest.mark.parametrize(
    "text",
    [
        "What do I have to buy?",
        "What did I have for lunch yesterday?",
        "Do I have time to learn piano?",
    ],
)
def test_non_calendar_questions_do_not_route(text: str) -> None:
    assert not user_message_requests_calendar_read(text)


@pytest.mark.parametrize(
    "text",
    ["What do I have on my grocery list?", "What do I have on my grocery list for tomorrow?"],
)
def test_list_questions_stay_with_lists(text: str) -> None:
    assert classify_turn_intent(text) != TurnIntent.CALENDAR_READ


def test_the_15th_resolves_to_the_15th() -> None:
    q = parse_calendar_query("What do I have on the 15th?", tz_name=_TZ, reference_utc=_REF)
    assert q.resolved
    assert (q.start_local.month, q.start_local.day) == (12, 15)
    assert "tomorrow" not in q.label.lower()


def test_dec_12_at_noon_resolves_to_that_day() -> None:
    q = parse_calendar_query("What do I have on December 12 at noon?", tz_name=_TZ, reference_utc=_REF)
    assert q.resolved
    assert (q.start_local.month, q.start_local.day) == (12, 12)
    assert "tomorrow" not in q.label.lower()
