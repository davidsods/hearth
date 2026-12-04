"""Stub capability deterministic replies."""

from __future__ import annotations

from hearth_daemon.action_verify import MSG_STUB_CALENDAR, MSG_STUB_EMAIL, MSG_STUB_REMINDER
from hearth_daemon.stub_capability_reply import finalize_stub_capability_turn_reply


def test_stub_reminder_replaces_poison_echo() -> None:
    reply = finalize_stub_capability_turn_reply(
        "Remind me at 5",
        "TOOL_ERROR: research_web_page is only for explicit web lookup requests.",
    )
    assert reply == MSG_STUB_REMINDER
    assert "not available yet" in reply.lower()
    assert "nothing was done" in reply.lower()
    assert "tool_error" not in reply.lower()


def test_stub_email_replaces_fixture_token() -> None:
    reply = finalize_stub_capability_turn_reply(
        "Email Sam about dinner",
        "hearth-e2e-ok3",
    )
    assert reply == MSG_STUB_EMAIL
    assert "not available yet" in reply.lower()
    assert "hearth-e2e" not in reply.lower()


def test_non_stub_turn_unchanged() -> None:
    original = "Paris is the capital of France."
    assert finalize_stub_capability_turn_reply("What is the capital of France?", original) == original


def test_stub_calendar_replaces_hybrid_unavailable_plus_fake_success() -> None:
    hybrid = (
        "I can't access your calendar directly. "
        "Here is what is on your calendar: Team standup at 9am."
    )
    reply = finalize_stub_capability_turn_reply(
        "What is on my calendar tomorrow?",
        hybrid,
    )
    assert reply == MSG_STUB_CALENDAR
    assert "can't read your calendar" in reply.lower()
    assert "not available yet" in reply.lower()
    assert "nothing was done" in reply.lower()
    assert "on your calendar:" not in reply.lower()