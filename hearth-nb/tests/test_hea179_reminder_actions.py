"""HEA-179 reminder early handler, routing, and eval twin tests."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

from hearth_nb.action_verify import MSG_REMINDER, MSG_REMINDER_CANCEL, ToolResultRecord, verify_claimed_actions
from hearth_nb.turn.handlers.reminder_early import parse_create_reminder, parse_list_reminder_request
from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.app import HearthSettings, chat
from hearth_nb.reminders.runtime import get_reminder_service, reset_reminder_service_for_tests
from hearth_nb.tool_prepare import offered_tools_for_user_turn
from hearth_nb.tools.reminders import reminder_tools
from test_hea179_reminder_cancel_regression import (
    _StreamingOllama,
    _boot,
    _gate,
    _settings,
    _stream_text,
    _stream_tool_call,
    streaming_ollama_url,
)

_EXPECTED_HONEST_CREATE = MSG_REMINDER

_REPO = Path(__file__).resolve().parents[2]
_YAML = _REPO / "evals/features/hea179-reminder-actions.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]
_FLAG = "HEARTH_NB_REMINDERS_ENABLED"


@pytest.fixture(autouse=True)
def _reset_reminders() -> None:
    reset_reminder_service_for_tests()
    yield
    reset_reminder_service_for_tests()


_FALSE_CREATE_PROMPT = "can you list my reminders?"
_FALSE_CREATE_REPLY = "Reminder is set for tomorrow."


def test_false_create_claim_corrected_when_only_list_reminders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_FLAG, "1")
    records = [ToolResultRecord("list_reminders", "No open reminders.", "ok")]
    out = verify_claimed_actions(_FALSE_CREATE_PROMPT, _FALSE_CREATE_REPLY, tool_results=records)
    assert out == MSG_REMINDER


def test_false_create_claim_corrected_when_list_plus_non_reminder_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live nb eval turns may record reminder plus extra tools; set claims still verify."""
    monkeypatch.setenv(_FLAG, "1")
    records = [
        ToolResultRecord("list_reminders", "No open reminders.", "ok"),
        ToolResultRecord("search_web", "No search results", "ok"),
    ]
    out = verify_claimed_actions(_FALSE_CREATE_PROMPT, _FALSE_CREATE_REPLY, tool_results=records)
    assert out == MSG_REMINDER


def test_false_create_claim_eval_prompt_defers_to_model_list_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hermetic twin for evals/features/hea179 false-create-claim-corrected."""
    monkeypatch.setenv(_FLAG, "1")
    assert parse_list_reminder_request(_FALSE_CREATE_PROMPT) is False
    assert parse_create_reminder(_FALSE_CREATE_PROMPT) is None
    names = offered_tools_for_user_turn(_FALSE_CREATE_PROMPT, [t.name for t in reminder_tools()])
    assert names == ["list_reminders"]


def test_mixed_reminder_plus_joke_does_not_use_early_create() -> None:
    mixed = "remind me at 9 about the dentist and also tell me a joke"
    assert parse_create_reminder(mixed) is None


def test_false_create_claim_corrected_through_chat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    streaming_ollama_url: str,
) -> None:
    _boot(monkeypatch, tmp_path, streaming_ollama_url)
    settings = _settings(tmp_path, streaming_ollama_url)
    _StreamingOllama.scripts = [
        _stream_tool_call("list_reminders", {}),
        _stream_text(_FALSE_CREATE_REPLY),
    ]
    reply = asyncio.run(
        chat(
            _FALSE_CREATE_PROMPT,
            settings=settings,
            chat_id="hea179-false-create",
            source_message_id="hea179-false-create",
        )
    )
    assert _EXPECTED_HONEST_CREATE.lower() in reply.lower()
    svc = get_reminder_service(settings)
    assert svc is not None
    assert not svc.store.list_for_chat("hea179-false-create")


def test_list_my_reminders_allowlist_offers_list_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "1")
    names = offered_tools_for_user_turn("list my reminders", [t.name for t in reminder_tools()])
    assert names == ["list_reminders"]


def test_create_allowlist_offers_add_and_cancel_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "1")
    create = offered_tools_for_user_turn(
        "Remind me at 9 about the dentist", [t.name for t in reminder_tools()]
    )
    assert "add_reminder" in create
    cancel = offered_tools_for_user_turn(
        "Cancel the reminder about the dentist", [t.name for t in reminder_tools()]
    )
    assert "cancel_reminder" in cancel
    assert "list_reminders" in cancel


def test_scoped_backstop_skips_non_reminder_cancel_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "1")
    user = "remove tomorrow's team standup from my calendar"
    reply = "Removed the standup from your calendar."
    out = verify_claimed_actions(user, reply, tool_results=[])
    assert MSG_REMINDER_CANCEL not in out


def test_scoped_backstop_corrects_false_cancel_on_reminder_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_FLAG, "1")
    from hearth_nb.action_verify import ToolResultRecord

    user = "Cancel the reminder about the dentist"
    records = [ToolResultRecord("list_reminders", "1 reminder(s):\n- dentist", "ok")]
    out = verify_claimed_actions(user, "Reminder cancelled.", tool_results=records)
    assert out == MSG_REMINDER_CANCEL


def test_deterministic_create_runs_without_model_tool_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    streaming_ollama_url: str,
) -> None:
    _boot(monkeypatch, tmp_path, streaming_ollama_url)
    settings = _settings(tmp_path, streaming_ollama_url)
    _StreamingOllama.scripts = [_stream_text("Reminder is set for tomorrow.")]

    reply = asyncio.run(
        chat(
            "Remind me at 9 about the dentist",
            settings=settings,
            chat_id="hea179-create",
            source_message_id="hea179-create",
        )
    )

    assert "Reminder set" in reply
    svc = get_reminder_service(settings)
    assert svc is not None
    rows = svc.store.list_for_chat("hea179-create")
    assert len(rows) == 1
    assert "dentist" in rows[0].text.lower()


def _seed_dentist_reminder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    streaming_ollama_url: str,
    *,
    chat_id: str,
) -> tuple[HearthSettings, ApprovalGate]:
    _boot(monkeypatch, tmp_path, streaming_ollama_url)
    settings = _settings(tmp_path, streaming_ollama_url)
    gate = _gate(tmp_path)
    _StreamingOllama.scripts = [_stream_text("ok")]
    asyncio.run(
        chat(
            "Remind me at 9 about the dentist",
            settings=settings,
            approval_gate=gate,
            chat_id=chat_id,
            source_message_id="add-1",
        )
    )
    return settings, gate


def test_cancel_prompt_then_yes_cancels_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    streaming_ollama_url: str,
) -> None:
    settings, gate = _seed_dentist_reminder(
        tmp_path, monkeypatch, streaming_ollama_url, chat_id="hea179-yes"
    )
    _StreamingOllama.scripts = []
    prompt = asyncio.run(
        chat(
            "Cancel the reminder about the dentist",
            settings=settings,
            approval_gate=gate,
            chat_id="hea179-yes",
            user_id="hea179-yes",
            source_message_id="cancel-1",
        )
    )
    assert "yes" in prompt.lower()
    svc = get_reminder_service(settings)
    assert svc is not None
    pending = svc.store.list_for_chat("hea179-yes")[0]
    assert pending.status == "pending"
    reminder_id = pending.id

    asyncio.run(
        chat(
            "yes",
            settings=settings,
            approval_gate=gate,
            chat_id="hea179-yes",
            user_id="hea179-yes",
            source_message_id="yes-1",
        )
    )
    row = svc.store.get(reminder_id)
    assert row is not None and row.status == "canceled"


def test_cancel_prompt_then_no_cancels_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    streaming_ollama_url: str,
) -> None:
    settings, gate = _seed_dentist_reminder(
        tmp_path, monkeypatch, streaming_ollama_url, chat_id="hea179-no"
    )
    _StreamingOllama.scripts = []
    asyncio.run(
        chat(
            "Cancel the reminder about the dentist",
            settings=settings,
            approval_gate=gate,
            chat_id="hea179-no",
            source_message_id="cancel-1",
        )
    )
    svc = get_reminder_service(settings)
    assert svc is not None

    asyncio.run(
        chat(
            "no",
            settings=settings,
            approval_gate=gate,
            chat_id="hea179-no",
            source_message_id="no-1",
        )
    )
    rows = svc.store.list_for_chat("hea179-no")
    assert len(rows) == 1 and rows[0].status == "pending"


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_eval_yaml_twin_parsing(case: dict) -> None:
    """Lightweight structural twin so CI YAML stays wired to HEA-179."""
    assert case["metadata"]["source"] == "HEA-179"
    assert case["evaluators"]