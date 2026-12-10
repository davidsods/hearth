"""HEA-256 Apple Reminders approval + fake EventKit backend."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from hearth_nb.apple_reminders import (
    FakeAppleRemindersBackend,
    classify_reminder_backend_route,
    set_apple_reminders_backend_for_tests,
    set_apple_reminders_clock_for_tests,
)
from hearth_nb.apple_reminders_idempotency import reset_apple_reminders_idempotency_for_tests
from hearth_nb.apple_reminders_turn import handle_apple_reminder_turn, register_apple_reminders_gate_executor
from hearth_nb.approvals import ApprovalGate
from hearth_nb.approvals_store import ApprovalsStore
from tests.approval_test_helpers import handle_user_reply_with_delivery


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


def test_routing_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "0")
    assert classify_reminder_backend_route("remind me to x") == "unavailable"
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    assert classify_reminder_backend_route("remind me to x") == "apple"
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    assert classify_reminder_backend_route("remind me to x") == "ask"
    assert classify_reminder_backend_route("remind me in apple reminders to x") == "apple"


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
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "0")
    monkeypatch.setattr(
        "hearth_nb.apple_reminders_turn.try_open_apple_reminders_approvals_store",
        lambda _d: None,
    )
    reply = handle_apple_reminder_turn("remind me to call mom", chat_id="c1", data_dir=tmp_path)
    assert reply is not None and "approvals store" in reply.lower()