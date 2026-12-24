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


_FALLBACK = "I can't add it to your calendar, but I created a reminder for Saturday at 11am"
_REMINDER = ToolResultRecord("add_reminder", "Created reminder id=r-1", "ok")


@pytest.mark.parametrize("calendar_failed", [False, True])
def test_confirmed_reminder_survives_calendar_correction(monkeypatch, calendar_failed):
    from hearth_nb.finalize_reply import finalize_turn_reply

    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    records = [_REMINDER]
    if calendar_failed:
        records.insert(0, ToolResultRecord("create_event", "Calendar unavailable", "error"))
    result = finalize_turn_reply(_REQUEST, _FALLBACK, tool_results=records)
    assert result == "I didn't add that to your calendar, but a reminder was created."
    assert verify_claimed_actions(_REQUEST, result, tool_results=records) == result


@pytest.mark.parametrize("records", [
    [],
    [ToolResultRecord("add_reminder", "Unavailable", "error")],
    [ToolResultRecord("add_reminder", "Skipped", "skipped")],
    [ToolResultRecord("add_reminder", "Pending", "approval_required")],
    [ToolResultRecord("list_reminders", "One reminder", "ok")],
])
def test_unconfirmed_reminder_cannot_back_fallback(monkeypatch, records):
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    assert verify_claimed_actions(_REQUEST, _FALLBACK, tool_results=records) == MSG_CALENDAR


def test_reminder_receipt_never_confirms_calendar_or_replaces_pending_prompt(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    assert verify_claimed_actions(_REQUEST, _MIXED, tool_results=[_REMINDER]) == MSG_CALENDAR
    pending = ToolResultRecord(
        "create_event", "APPROVAL_REQUIRED — Do not claim the action completed.", "approval_required"
    )
    result = verify_claimed_actions(_REQUEST, _FALLBACK, tool_results=[pending, _REMINDER])
    assert "waiting for your approval" in result


def test_confirmed_reminder_does_not_preserve_unbacked_booking_or_time(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    reply = "I booked your haircut and I created a reminder for Saturday at 11am."
    assert verify_claimed_actions(_REQUEST, reply, tool_results=[_REMINDER]) == (
        "I didn't add that to your calendar, but a reminder was created."
    )
