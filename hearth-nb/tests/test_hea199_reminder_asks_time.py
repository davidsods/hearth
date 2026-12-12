"""HEA-199: an unbacked reminder claim on a request with no time asks for the time.

On the Mac (gpt-oss:20b) "Remind me to water the plants." got "I didn't set a
reminder — nothing was scheduled.": honest, but the user never learns what is
missing. The correction now asks when, in plain words, with no field names.
"""

from __future__ import annotations

import pytest

from hearth_nb.action_verify import (
    MSG_REMINDER,
    MSG_REMINDER_ASK_TIME,
    ToolResultRecord,
    verify_claimed_actions,
)

_FLAG = "HEARTH_NB_REMINDERS_ENABLED"
_CLAIM = "Sure! I'll remind you to water the plants."


@pytest.fixture(autouse=True)
def _reminders_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "1")


@pytest.mark.parametrize(
    "prompt",
    [
        "Remind me to water the plants.",
        "remind me to call the dentist",
        "Set a reminder to renew my passport.",
    ],
)
def test_no_time_asks_when(prompt: str) -> None:
    out = verify_claimed_actions(prompt, _CLAIM, tool_results=[])
    assert out == MSG_REMINDER_ASK_TIME
    low = out.lower()
    assert "when" in low
    for field in ("source message", "message id", "parameter", "argument", "due_at"):
        assert field not in low


@pytest.mark.parametrize(
    "prompt",
    [
        "Remind me tomorrow at 9 to take out the trash.",
        "Remind me to call mom at 6",
        "remind me in 10 minutes to check the oven",
        "Remind me on Friday to pay rent.",
        "Remind me tonight to lock the door.",
    ],
)
def test_with_a_time_keeps_the_plain_correction(prompt: str) -> None:
    assert verify_claimed_actions(prompt, _CLAIM, tool_results=[]) == MSG_REMINDER


def test_non_create_turn_keeps_the_plain_correction() -> None:
    out = verify_claimed_actions(
        "can you list my reminders?",
        "Reminder is set for tomorrow.",
        tool_results=[ToolResultRecord(name="list_reminders", content="[]", status="ok")],
    )
    assert out == MSG_REMINDER


def test_ask_time_reply_is_left_alone() -> None:
    assert (
        verify_claimed_actions("Remind me to water the plants.", MSG_REMINDER_ASK_TIME, tool_results=[])
        == MSG_REMINDER_ASK_TIME
    )


def test_model_question_about_time_is_not_corrected() -> None:
    reply = "Sure — when would you like me to remind you to water the plants?"
    assert verify_claimed_actions("Remind me to water the plants.", reply, tool_results=[]) == reply
