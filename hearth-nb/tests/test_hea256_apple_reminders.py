"""HEA-256 Apple Reminders approval + fake EventKit backend."""

from __future__ import annotations

import sys
import types
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from hearth_nb.apple_reminders import (
    FakeAppleRemindersBackend,
    build_ns_date_components_for_due_at,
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


def test_build_ns_date_components_for_due_at() -> None:
    tz = ZoneInfo("America/Los_Angeles")
    due = datetime(2026, 12, 9, 18, 0, 0, tzinfo=tz)
    if sys.platform == "darwin":
        pytest.importorskip("Foundation")
        comps = build_ns_date_components_for_due_at(due, tz)
        assert comps.year() == 2026
        assert comps.month() == 12
        assert comps.day() == 9
        assert comps.hour() == 18
        assert comps.minute() == 0
        assert comps.second() == 0
        tz_obj = comps.timeZone()
        assert tz_obj is not None
        assert tz_obj.name() == "America/Los_Angeles"
        return

    calls: list[tuple[str, object]] = []

    class _StrictComps:
        def alloc(self) -> _StrictComps:
            return self

        def init(self) -> _StrictComps:
            return self

        def setYear_(self, value: int) -> None:
            calls.append(("setYear_", value))

        def setMonth_(self, value: int) -> None:
            calls.append(("setMonth_", value))

        def setDay_(self, value: int) -> None:
            calls.append(("setDay_", value))

        def setHour_(self, value: int) -> None:
            calls.append(("setHour_", value))

        def setMinute_(self, value: int) -> None:
            calls.append(("setMinute_", value))

        def setSecond_(self, value: int) -> None:
            calls.append(("setSecond_", value))

        def setTimeZone_(self, value: object) -> None:
            calls.append(("setTimeZone_", value))

    strict_comps = _StrictComps()

    class _NSDateComponentsType:
        @staticmethod
        def alloc() -> _StrictComps:
            return strict_comps.alloc()

    fake_tz = types.SimpleNamespace(name=lambda: "America/Los_Angeles")

    class _NSTimeZoneType:
        @staticmethod
        def timeZoneWithName_(name: str) -> object:
            calls.append(("timeZoneWithName_", name))
            assert name == "America/Los_Angeles"
            return fake_tz

    fake_foundation = types.SimpleNamespace(
        NSDateComponents=_NSDateComponentsType(),
        NSTimeZone=_NSTimeZoneType(),
    )
    with patch.object(sys, "platform", "darwin"):
        with patch.dict(sys.modules, {"Foundation": fake_foundation}):
            comps = build_ns_date_components_for_due_at(due, tz)
    assert comps is strict_comps
    assert calls == [
        ("setYear_", 2026),
        ("setMonth_", 12),
        ("setDay_", 9),
        ("setHour_", 18),
        ("setMinute_", 0),
        ("setSecond_", 0),
        ("timeZoneWithName_", "America/Los_Angeles"),
        ("setTimeZone_", fake_tz),
    ]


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


def test_routing_cancel_stays_hearth_when_both_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """HEA-256 must not steal cancel/list turns into the backend-choice prompt."""
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    cancel = "Cancel the reminder about the dentist"
    assert classify_reminder_backend_route(cancel) == "hearth"
    assert apple_reminder_turn_should_run(cancel) is False


@pytest.mark.parametrize(
    "prompt",
    [
        "remind me in Apple Reminders to update my resume at 5pm",
        "remind me in apple reminders to complete the quarterly review",
        "remind me in Apple Reminders to change the oil tomorrow",
        "remind me in Apple Reminders to cancel my gym membership on Friday",
    ],
)
def test_apple_named_add_with_lifecycle_words_in_title_routes_apple(
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
) -> None:
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    assert classify_reminder_backend_route(prompt) == "apple"
    assert apple_reminder_turn_should_run(prompt) is True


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


def test_both_on_unnamed_ask_before_confirm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, gate: ApprovalGate
) -> None:
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    reply = handle_apple_reminder_turn(
        "remind me to water plants at 5pm",
        chat_id="ask",
        data_dir=tmp_path,
        approval_gate=gate,
        user_id="u1",
    )
    assert reply is not None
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