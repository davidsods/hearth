"""HEA-199: add_reminder must not surface internal ids or require user-provided anchors."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.approval_prompt import format_pending_tool_args
from hearth_nb.reminders.runtime import (
    ReminderTurnContext,
    reset_reminder_service_for_tests,
    reset_reminder_turn_source_anchor,
    resolve_reminder_source_message_id,
    set_reminder_turn_context,
)
from hearth_nb.tools.gated import ApprovalGatedTool
from hearth_nb.tools.reminders import reminder_tools
from nanobot.agent.tools.base import Tool, ToolResult

_DUE = "2026-12-07T17:00:00+00:00"


@pytest.fixture(autouse=True)
def _reset_reminders() -> None:
    reset_reminder_service_for_tests()
    yield
    reset_reminder_service_for_tests()


def test_add_reminder_without_turn_context_sets_pending_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(_add_reminder_without_turn_context_sets_pending_row(tmp_path, monkeypatch))


async def _add_reminder_without_turn_context_sets_pending_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    set_reminder_turn_context(None)

    add = next(tool for tool in reminder_tools() if tool.name == "add_reminder")
    body = str(
        await add.execute(
            title="call the dentist",
            due_iso=_DUE,
            _hearth_chat_id="chat-199",
            _hearth_user_turn_text="Remind me at 5 to call the dentist",
        )
    )
    assert "source message id" not in body.lower()
    assert not body.startswith("TOOL_ERROR")
    assert body.lower().startswith("reminder set")

    from hearth_nb.store.db import resolve_hearth_db_path

    db = resolve_hearth_db_path(tmp_path / "data")
    assert db.is_file()
    import sqlite3

    rows = sqlite3.connect(db).execute(
        "SELECT status, text FROM reminders WHERE chat_id=? AND status='pending'",
        ("chat-199",),
    ).fetchall()
    assert rows and "dentist" in rows[0][1]


def test_reminders_default_off_when_flag_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb.reminders.runtime import nb_reminders_enabled

    monkeypatch.delenv("HEARTH_NB_REMINDERS_ENABLED", raising=False)
    assert nb_reminders_enabled() is False


def test_stub_refusal_expected_when_reminders_default_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hearth_nb_dev.test_quality.stub_flags import stub_refusal_expected

    monkeypatch.delenv("HEARTH_NB_REMINDERS_ENABLED", raising=False)
    assert stub_refusal_expected("reminder") is True


def test_resolve_reminder_source_message_id_is_stable_within_turn() -> None:
    reset_reminder_turn_source_anchor()
    first = resolve_reminder_source_message_id(None)
    second = resolve_reminder_source_message_id(None)
    assert first == second
    assert first.startswith("nb-turn:")


def test_gated_reminder_tool_ignores_model_hearth_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(_gated_reminder_tool_ignores_model_hearth_keys(tmp_path, monkeypatch))


async def _gated_reminder_tool_ignores_model_hearth_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    captured: dict[str, Any] = {}

    set_reminder_turn_context(
        ReminderTurnContext(
            chat_id="server-chat",
            user_turn_text="Remind me at 5",
            source_message_id="tg-msg-42",
        )
    )

    class _CaptureAdd(Tool):
        @property
        def name(self) -> str:
            return "add_reminder"

        @property
        def description(self) -> str:
            return "capture"

        @property
        def parameters(self) -> dict[str, Any]:
            return {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}

        async def execute(self, **kwargs: Any) -> ToolResult:
            captured.update(kwargs)
            return ToolResult("ok")

    gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))
    wrapped = ApprovalGatedTool(_CaptureAdd(), gate=gate, chat_id="server-chat", impact=None)
    await wrapped.execute(
        title="dentist",
        _hearth_chat_id="model-fake-chat",
        _hearth_source_message_id="model-fake-sid",
        _hearth_user_turn_text="model fake text",
    )
    assert captured["_hearth_chat_id"] == "server-chat"
    assert captured["_hearth_source_message_id"] == "tg-msg-42"
    assert captured["_hearth_user_turn_text"] == "Remind me at 5"


def test_approval_copy_hides_hearth_turn_meta_keys() -> None:
    rendered = format_pending_tool_args(
        {
            "text_match": "dentist",
            "_hearth_chat_id": "1",
            "_hearth_user_turn_text": "Remind me",
            "_hearth_source_message_id": "nb-turn:abc",
        }
    )
    assert "text_match" in rendered
    assert "_hearth_" not in rendered