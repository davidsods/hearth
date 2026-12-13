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


# --- HEA-199 Mac finding (gpt-oss, 8a5d2d67): "Remind me to water the plants." routed to the
# stub with no tools ("can't set reminders without an allowed MCP server"). The early handler
# now asks for the time without calling the model or storing anything.

import asyncio  # noqa: E402
from pathlib import Path  # noqa: E402

from hearth_nb.app import chat  # noqa: E402
from hearth_nb.reminders.runtime import get_reminder_service, reset_reminder_service_for_tests  # noqa: E402
from hearth_nb.turn.handlers.reminder_early import (  # noqa: E402
    parse_create_reminder,
    parse_create_reminder_missing_time,
)
from test_hea179_reminder_cancel_regression import (  # noqa: E402
    _StreamingOllama,
    _boot,
    _settings,
    streaming_ollama_url,  # noqa: F401
)


@pytest.mark.parametrize(
    ("text", "task"),
    [
        ("Remind me to water the plants.", "water the plants"),
        ("remind me to call my mom", "call your mom"),
        ("Please remind me to renew the passport!", "renew the passport"),
    ],
)
def test_missing_time_parse(text: str, task: str) -> None:
    assert parse_create_reminder_missing_time(text) == task


@pytest.mark.parametrize(
    "text",
    [
        "Remind me tomorrow at 9 to take out the trash.",
        "Remind me to call mom at 6",
        "remind me to check my email",
        "Remind me what I said yesterday",
        "Remind me to water the plants and then search the web for fertilizer",
    ],
)
def test_missing_time_parse_skips_other_shapes(text: str) -> None:
    assert parse_create_reminder_missing_time(text) is None


def test_timed_create_still_parses() -> None:
    assert parse_create_reminder("Remind me tomorrow at 9 to take out the trash.") == "take out the trash"


@pytest.mark.parametrize("apple_on", [False, True])
def test_missing_time_through_chat_asks_when_and_stores_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    streaming_ollama_url: str,  # noqa: F811
    apple_on: bool,
) -> None:
    reset_reminder_service_for_tests()
    _boot(monkeypatch, tmp_path, streaming_ollama_url)
    if apple_on:
        monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    settings = _settings(tmp_path, streaming_ollama_url)
    _StreamingOllama.scripts = []  # the model must not be called
    try:
        reply = asyncio.run(
            chat(
                "Remind me to water the plants.",
                settings=settings,
                chat_id="hea199-no-time",
                source_message_id="hea199-no-time",
            )
        )
    finally:
        reset_reminder_service_for_tests()
    assert reply == "When should I remind you to water the plants?"
    svc = get_reminder_service(settings)
    assert svc is not None
    assert not svc.store.list_for_chat("hea199-no-time")
