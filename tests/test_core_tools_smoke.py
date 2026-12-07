"""Smoke paths for M3 tools and approval gates."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel

from hearth_daemon.approvals import ApprovalGate, ImpactTag, register_default_executors
from hearth_daemon.config import Settings
from hearth_daemon.memory import MemoryStore
from hearth_daemon.tools.registry import register_core_tools
from hearth_daemon.tools.email_adapter import email_stub_log, reset_email_stub_log
from hearth_daemon.tools.calendar_adapter import calendar_stub_log, reset_calendar_stub_log
from hearth_daemon.tools.reminders_adapter import create_reminder_stub, reminder_stub_log, reset_reminder_stub_log


@pytest.fixture(autouse=True)
def _clear_logs() -> None:
    reset_email_stub_log()
    reset_calendar_stub_log()
    reset_reminder_stub_log()
    yield


@pytest.fixture
def gate(tmp_path: Path) -> ApprovalGate:
    store = MemoryStore(tmp_path / "hearth.db")
    gate = ApprovalGate(store)
    register_default_executors(gate)
    return gate


def test_email_send_requires_yes(gate: ApprovalGate) -> None:
    chat = "1"
    gate.request(
        chat,
        action_type="email_send",
        impact=ImpactTag.OUTBOUND,
        summary="Send email",
        payload={"to": "a@b.com", "subject": "Hi", "body": "Body"},
    )
    assert email_stub_log() == []
    gate.handle_user_reply(chat, "yes")
    assert email_stub_log() == [
        {"to": "a@b.com", "subject": "Hi", "body": "Body"},
    ]


def test_send_email_tool_call_waits_for_yes(gate: ApprovalGate, tmp_path: Path) -> None:
    """A model's send_email call must park at the gate, not deliver."""
    args = {"to_address": "a@b.com", "subject": "Hi", "body": "Body"}
    # A bare agent: the daemon hides this stub tool from the model per turn.
    agent = Agent(TestModel(call_tools=["send_email"]), deps_type=SimpleNamespace)
    register_core_tools(agent, Settings(data_dir=tmp_path / "data"))

    def send_args(messages: list, info: AgentInfo) -> ModelResponse:
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart("send_email", args)])
        return ModelResponse(parts=[TextPart("waiting")])

    agent.run_sync(
        "send it",
        model=FunctionModel(send_args),
        deps=SimpleNamespace(approvals=gate, chat_id="3"),
    )
    assert email_stub_log() == []
    assert gate.has_pending("3")
    gate.handle_user_reply("3", "yes")
    assert email_stub_log() == [{"to": "a@b.com", "subject": "Hi", "body": "Body"}]


def test_calendar_create_with_attendees_gated(gate: ApprovalGate) -> None:
    chat = "2"
    gate.request(
        chat,
        action_type="calendar_create",
        impact=ImpactTag.OUTBOUND,
        summary="Create with invite",
        payload={
            "title": "Sync",
            "start_iso": "2026-01-01T10:00:00",
            "end_iso": "2026-01-01T11:00:00",
            "attendees": ["friend@example.com"],
        },
    )
    assert calendar_stub_log() == []
    gate.handle_user_reply(chat, "yes")
    assert len(calendar_stub_log()) == 1
    assert calendar_stub_log()[0]["title"] == "Sync"


def test_add_reminder_no_approval() -> None:
    msg = create_reminder_stub("Pick up package", due_iso=None)
    assert "Created reminder" in msg
    assert len(reminder_stub_log()) == 1