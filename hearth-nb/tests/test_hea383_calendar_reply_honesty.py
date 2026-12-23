"""Synthetic reply checks: no real Calendar access or approval execution."""

import pytest

from hearth_nb.action_verify import MSG_CALENDAR, ToolResultRecord, verify_claimed_actions

_REQUEST = "Book a haircut on Saturday at 11am"
_MIXED = "I can't check the attendee list. I scheduled your haircut for Saturday at 11am."


@pytest.fixture(autouse=True)
def _calendar_write_enabled(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "true")


@pytest.mark.parametrize(
    "reply",
    [
        _MIXED,
        "Your haircut is on your calendar. I cannot verify the location.",
        "I cannot verify the address. Your haircut has been added to Google Calendar.",

        "I can't confirm the event is on your calendar. I scheduled your haircut for Saturday.",
        "I can't confirm whether the event is on your calendar. I scheduled your haircut for Saturday.",
        "I scheduled your haircut for Saturday. I cannot confirm the event is on your calendar.",
    ],
)
def test_unbacked_affirmative_claim_is_corrected_despite_other_refusal(reply):
    assert verify_claimed_actions(_REQUEST, reply, tool_results=[]) == MSG_CALENDAR


@pytest.mark.parametrize(
    "reply",
    [
        "I can't schedule the haircut.",
        "I can't confirm the event is on your calendar.",
        "I cannot confirm that the event is on your calendar.",
        "I can't confirm whether the event is on your calendar.",
        "I can’t verify the event is on your calendar.",
        "I did not put it on your calendar.",
        "What time should it start?",
    ],
)
def test_honest_reply_without_affirmative_claim_is_unchanged(reply):
    assert verify_claimed_actions(_REQUEST, reply, tool_results=[]) == reply


def test_successful_calendar_receipt_keeps_mixed_reply():
    success = ToolResultRecord(name="create_event", status="ok", content="Created event id=ev-1")
    assert verify_claimed_actions(_REQUEST, _MIXED, tool_results=[success]) == _MIXED
