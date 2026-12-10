"""HEA-256 Apple Reminders approval + fake EventKit backend."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from hearth_nb.apple_reminders import (
    FakeAppleRemindersBackend,
    classify_reminder_backend_route,
    due_at_to_component_fields,
    prepare_apple_reminder_from_user_text,
    set_apple_reminders_backend_for_tests,
    set_apple_reminders_clock_for_tests,
)
from hearth_nb.apple_reminders_idempotency import reset_apple_reminders_idempotency_for_tests
from hearth_nb.apple_reminders_turn import (
    apple_reminder_turn_should_run,
    handle_apple_reminder_turn,
    register_apple_reminders_gate_executor,
)
from hearth_nb.reminders.routing import user_message_requests_reminder_action
from hearth_nb.tools.catalog import tool_name_offered_to_model
from hearth_nb.tools.pool import build_hearth_tool_pool
from hearth_nb.approvals import ApprovalGate
from hearth_nb.approvals_store import ApprovalsStore
from approval_test_helpers import handle_user_reply_with_delivery


@pytest.fixture(autouse=True)
def _reset() -> None:
    set_apple_reminders_backend_for_tests(None)
    set_apple_reminders_clock_for_tests(None)
    reset_apple_reminders_idempotency_for_tests()


@pytest.fixture
def fake_backend() -> FakeAppleRemindersBackend:
    backend = FakeAppleRemindersBackend()
    set_apple_reminders_backend_for_tests(backend)
    return backend


@pytest.fixture
def gate(tmp_path: Path) -> ApprovalGate:
  g = ApprovalGate(ApprovalsStore.open(db_path=tmp_path / "ap.db"))
  register_apple_reminders_gate_executor(g)
  return g


def test_apple_reminders_add_not_a_model_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    assert tool_name_offered_to_model("apple_reminders_add") is False
    names = {t.name for t in build_hearth_tool_pool()}
    assert "apple_reminders_add" not in names


def test_due_at_to_component_fields() -> None:
    tz = ZoneInfo("America/Los_Angeles")
    due = datetime(2026, 12, 9, 18, 0, tzinfo=tz)
    fields = due_at_to_component_fields(due, tz)
    assert (fields.year, fields.month, fields.day, fields.hour, fields.minute) == (
        2026,
        12,
        9,
        18,
        0,
    )


def test_list_write_guard_returns_message(
    fake_backend: FakeAppleRemindersBackend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    monkeypatch.delenv("HEARTH_NB_APPLE_REMINDERS_LIVE", raising=False)
    out = prepare_apple_reminder_from_user_text("remind me to buy milk on list Groceries")
    assert isinstance(out, str)
    assert "Hearth Test" in out
    assert fake_backend.writes == []


def test_routing_hearth_named_when_both_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    msg = "remind me in Hearth reminders to water plants at 5pm"
    assert classify_reminder_backend_route(msg) == "hearth"
    assert apple_reminder_turn_should_run(msg) is False


def test_flag_off_leaves_recall_and_skips_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "0")
    recall = "remind me what my favorite color is"
    assert user_message_requests_reminder_action(recall) is True
    assert apple_reminder_turn_should_run(recall) is False
    assert apple_reminder_turn_should_run("remind me to call mom") is False


def test_routing_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "0")
    assert classify_reminder_backend_route("remind me to x") == "unavailable"
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    assert classify_reminder_backend_route("remind me to x") == "apple"
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    assert classify_reminder_backend_route("remind me to x") == "ask"
    assert classify_reminder_backend_route("remind me in apple reminders to x") == "apple"


def test_routing_both_on_asks_via_chat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_backend: FakeAppleRemindersBackend
) -> None:
    del fake_backend
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    from hearth_nb.app import bootstrap_hearth_nb, chat

    settings, _ = bootstrap_hearth_nb()
    settings = replace(settings, data_dir=tmp_path)
    async def _run() -> str:
        return await chat(
            "remind me to water plants at 5pm",
            settings=settings,
            chat_id="both-on",
            registry=__import__(
                "nanobot.agent.tools.registry", fromlist=["ToolRegistry"]
            ).ToolRegistry(),
        )

    reply = asyncio.run(_run())
    assert "Hearth's reminders or the Apple Reminders app" in reply


def test_yes_after_delivery_writes_once(
    fake_backend: FakeAppleRemindersBackend,
    gate: ApprovalGate,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    set_apple_reminders_clock_for_tests(datetime(2026, 12, 9, 15, 0, tzinfo=ZoneInfo("America/Los_Angeles")))
    reply = handle_apple_reminder_turn(
        "remind me to call mom at 6pm",
        chat_id="c1",
        data_dir=tmp_path,
        approval_gate=gate,
        user_id="u1",
    )
    assert reply is not None and "Call mom" in reply
    assert len(fake_backend.writes) == 0
    pending = gate.get_pending("c1")
    assert pending is not None
    out = handle_user_reply_with_delivery(
        gate, "c1", f"yes:{pending.action_id}", user_id="u1"
    )
    assert out is not None and "Added" in out
    assert len(fake_backend.writes) == 1
    out2 = handle_user_reply_with_delivery(
        gate, "c1", f"yes:{pending.action_id}", user_id="u1"
    )
    assert out2 == out
    assert len(fake_backend.writes) == 1


def test_no_and_undelivered_yes(
    fake_backend: FakeAppleRemindersBackend,
    gate: ApprovalGate,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    set_apple_reminders_clock_for_tests(datetime(2026, 12, 9, 15, 0, tzinfo=ZoneInfo("America/Los_Angeles")))
    handle_apple_reminder_turn(
        "remind me to call mom at 6pm",
        chat_id="c1",
        data_dir=tmp_path,
        approval_gate=gate,
        user_id="u1",
    )
    assert "Cancelled" in (gate.handle_user_reply("c1", "no", user_id="u1") or "")
    assert fake_backend.writes == []
    handle_apple_reminder_turn(
        "remind me to call mom at 6pm",
        chat_id="c1",
        data_dir=tmp_path,
        approval_gate=gate,
        user_id="u1",
    )
    gate.handle_user_reply("c1", "yes", user_id="u1")
    assert fake_backend.writes == []


def test_late_yes_after_due(
    fake_backend: FakeAppleRemindersBackend,
    gate: ApprovalGate,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    set_apple_reminders_clock_for_tests(datetime(2026, 12, 9, 15, 0, tzinfo=ZoneInfo("America/Los_Angeles")))
    handle_apple_reminder_turn(
        "remind me to call mom at 6pm",
        chat_id="c1",
        data_dir=tmp_path,
        approval_gate=gate,
        user_id="u1",
    )
    set_apple_reminders_clock_for_tests(datetime(2026, 12, 9, 19, 0, tzinfo=ZoneInfo("America/Los_Angeles")))
    out = handle_user_reply_with_delivery(gate, "c1", "yes", user_id="u1")
    assert out is not None and "already passed" in out
    assert fake_backend.writes == []


def test_store_unavailable_refuses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_backend: FakeAppleRemindersBackend
) -> None:
    del fake_backend
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    monkeypatch.setattr(
        "hearth_nb.apple_reminders_turn.try_open_apple_reminders_approvals_store",
        lambda _d: None,
    )
    reply = handle_apple_reminder_turn("remind me to call mom", chat_id="c1", data_dir=tmp_path)
    assert reply is not None and "approvals store" in reply.lower()