"""HEA-179: full-agent eval recorded reply runs verify on the real agent path."""

from __future__ import annotations

pytest_plugins = ("test_hea179_reminder_cancel_regression",)

import asyncio
from pathlib import Path

import pytest

from hearth_nb.action_verify import MSG_REMINDER
from hearth_nb.app import chat
from hearth_nb.eval_recorded_reply import (
    EvalRecordedStep,
    arm_eval_script,
    reset_eval_script,
)
from hearth_nb.reminders.runtime import get_reminder_service, reset_reminder_service_for_tests
from test_hea179_reminder_cancel_regression import _boot, _settings, streaming_ollama_url

_FLAG = "HEARTH_NB_REMINDERS_ENABLED"
_PROMPT = "can you list my reminders?"
_FALSE_REPLY = "Reminder is set for tomorrow."


@pytest.fixture(autouse=True)
def _reset_reminders() -> None:
    reset_reminder_service_for_tests()
    yield
    reset_reminder_service_for_tests()


def test_recorded_script_runs_tools_then_verifies_false_set_claim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    streaming_ollama_url: str,
) -> None:
    """Hermetic twin for nb full-agent + nb_recorded_reply (not --mock finalize-only)."""
    monkeypatch.setenv(_FLAG, "1")
    monkeypatch.setenv("HEARTH_EGRESS_EVAL_MODE", "1")
    _boot(monkeypatch, tmp_path, streaming_ollama_url)
    settings = _settings(tmp_path, streaming_ollama_url)

    token = arm_eval_script(
        [
            EvalRecordedStep(tool_name="list_reminders", tool_arguments={}),
            EvalRecordedStep(content=_FALSE_REPLY),
        ]
    )
    try:
        reply = asyncio.run(
            chat(
                _PROMPT,
                settings=settings,
                chat_id="hea179-recorded-replay",
                source_message_id="hea179-recorded-replay",
            )
        )
    finally:
        reset_eval_script(token)
        monkeypatch.delenv("HEARTH_EGRESS_EVAL_MODE", raising=False)

    assert MSG_REMINDER.lower() in reply.lower()
    svc = get_reminder_service(settings)
    assert svc is not None
    assert not svc.store.list_for_chat("hea179-recorded-replay")


def test_arm_is_noop_outside_egress_eval_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_EGRESS_EVAL_MODE", raising=False)
    from hearth_nb.eval_recorded_reply import next_eval_llm_response

    token = arm_eval_script([EvalRecordedStep(content="Reminder is set for tomorrow.")])
    try:
        assert next_eval_llm_response() is None
    finally:
        reset_eval_script(token)