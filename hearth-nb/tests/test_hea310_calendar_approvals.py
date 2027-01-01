"""HEA-310 calendar approval safety with a synthetic EventKit backend."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest

from approval_test_helpers import simulate_confirm_prompt_delivered_for_test
from hearth_nb import approvals_store
from hearth_nb.approvals import (
    _APPROVAL_USER_ID,
    PERSISTED_APPROVALS_FLAG,
    ApprovalGate,
    ImpactTag,
    PendingAction,
    PendingApprovalStore,
    bind_approval_user_id,
)
from hearth_nb.calendar_write import (
    FakeCalendarWriteBackend,
    execute_create_event,
    set_calendar_write_backend_for_tests,
    validate_create_request,
)
from hearth_nb.calendar_write_idempotency import get_bound_event_id
from hearth_nb.store.db import drop_hearth_db_handle, get_hearth_db
from hearth_nb.tools.calendar_write import CreateEventTool, UpdateEventTool
from hearth_nb.tools.gated import ApprovalGatedTool

CHAT_ID = "310"
USER_ID = "311"
OTHER_USER_ID = "312"
EVENT_ARGS = {"title": "Synthetic planning session", "start": "2026-12-16T16:00:00Z"}


@pytest.fixture
def backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeCalendarWriteBackend]:
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.delenv("HEARTH_NB_PERSISTED_APPROVALS_ENABLED", raising=False)
    monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    fake = FakeCalendarWriteBackend()
    set_calendar_write_backend_for_tests(fake)
    try:
        yield fake
    finally:
        set_calendar_write_backend_for_tests(None)


@pytest.fixture
def gate(tmp_path: Path, backend: FakeCalendarWriteBackend) -> ApprovalGate:
    return ApprovalGate(PendingApprovalStore(tmp_path / "hearth.db"))


def _request_calendar(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, tool_name: str = "create_event"
) -> PendingAction:
    if tool_name == "update_event":
        execute_create_event(validate_create_request(**EVENT_ARGS))
        args = {"event_id": next(iter(backend.events)), "start": "2026-12-16T18:00:00Z"}
        inner = UpdateEventTool()
    else:
        args = EVENT_ARGS
        inner = CreateEventTool()
    tool = ApprovalGatedTool(inner, gate=gate, chat_id=CHAT_ID, impact=ImpactTag.OUTBOUND)
    token = bind_approval_user_id(USER_ID)
    try:
        result = str(asyncio.run(tool.execute(**args)))
    finally:
        _APPROVAL_USER_ID.reset(token)
    pending = gate.get_pending(CHAT_ID)
    assert pending is not None and pending.action_type == tool_name
    assert gate.has_pending(CHAT_ID)
    assert "APPROVAL_REQUIRED" in result
    assert f"yes:{pending.action_id}" in result
    return pending


def _request_clear_list(gate: ApprovalGate) -> None:
    gate.request(
        CHAT_ID, action_type="clear_list", impact=ImpactTag.DESTRUCTIVE,
        summary="Clear shopping list", payload={"list_name": "shopping"}, user_id=USER_ID,
    )


@pytest.mark.parametrize("tool_name", ["create_event", "update_event"])
def test_calendar_approval_uses_persisted_store_with_flag_unset(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, tmp_path: Path, tool_name: str
) -> None:
    pending = _request_calendar(gate, backend, tool_name)
    with closing(sqlite3.connect(tmp_path / "hearth.db")) as conn:
        assert conn.execute("SELECT id, tool, user_id, status FROM approvals").fetchall() == [
            (pending.action_id, tool_name, USER_ID, "pending")
        ]
        assert conn.execute("SELECT * FROM pending_approvals").fetchall() == []
    if tool_name == "update_event":
        assert get_bound_event_id(pending.action_id) == pending.payload["event_id"]


@pytest.mark.parametrize("tool_name", ["create_event", "update_event"])
@pytest.mark.parametrize("elapsed", [300, 301])
def test_calendar_approval_ttl_is_300s_and_expired_yes_does_not_write(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, tool_name: str, elapsed: int,
) -> None:
    now = datetime(2026, 12, 15, 18, tzinfo=UTC)
    monkeypatch.setattr(approvals_store, "_utc_now", lambda: now)
    pending = _request_calendar(gate, backend, tool_name)
    simulate_confirm_prompt_delivered_for_test(gate, CHAT_ID)
    create = Mock(wraps=backend.create_event)
    update = Mock(wraps=backend.update_event)
    monkeypatch.setattr(backend, "create_event", create)
    monkeypatch.setattr(backend, "update_event", update)
    with closing(sqlite3.connect(tmp_path / "hearth.db")) as conn:
        created_at, expires_at = conn.execute(
            "SELECT created_at, expires_at FROM approvals WHERE id=?", (pending.action_id,)
        ).fetchone()
        ttl = datetime.fromisoformat(expires_at) - datetime.fromisoformat(created_at)
        assert ttl == timedelta(seconds=300)
        now += timedelta(seconds=elapsed)
        assert gate.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID) == (
            "That approval has expired. I did not run the action."
        )
        assert conn.execute("SELECT status FROM approvals").fetchone() == ("expired",)
    create.assert_not_called()
    update.assert_not_called()


@pytest.mark.parametrize("tool_name", ["create_event", "update_event"])
def test_calendar_yes_from_other_user_same_chat_does_not_execute(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, tool_name: str
) -> None:
    pending = _request_calendar(gate, backend, tool_name)
    simulate_confirm_prompt_delivered_for_test(gate, CHAT_ID)
    before = dict(backend.events)
    for text in ("yes", f"yes:{pending.action_id}"):
        assert gate.handle_user_reply(CHAT_ID, text, user_id=OTHER_USER_ID) == (
            "That confirmation does not match a pending approval. I did not run anything."
        )
    assert backend.events == before
    assert backend.update_call_count == 0
    reply = gate.handle_user_reply(CHAT_ID, f"yes:{pending.action_id}", user_id=USER_ID)
    expected = "Updated" if tool_name == "update_event" else "Created"
    assert reply and reply.startswith(f"{expected} calendar event")
    assert backend.events != before


def test_calendar_yes_before_confirm_delivered_does_not_execute(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend
) -> None:
    pending = _request_calendar(gate, backend)
    for text in ("yes", f"yes:{pending.action_id}"):
        reply = gate.handle_user_reply(CHAT_ID, text, user_id=USER_ID)
        assert reply == pending.payload["confirm_prompt"]
    assert not backend.events
    assert gate.get_pending(CHAT_ID) == pending


def test_calendar_duplicate_yes_creates_one_event(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, tmp_path: Path
) -> None:
    pending = _request_calendar(gate, backend)
    simulate_confirm_prompt_delivered_for_test(gate, CHAT_ID)
    created = gate.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID)
    assert created and created.startswith("Created calendar event")
    assert gate.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID) is None
    assert gate.handle_approval_callback(
        chat_id=CHAT_ID, user_id=USER_ID, approved=True,
        approval_id=pending.action_id, message_id=None,
    ) == created
    assert len(backend.events) == 1
    with closing(sqlite3.connect(tmp_path / "nb" / "calendar-write-idempotency.db")) as conn:
        assert conn.execute(
            "SELECT approval_id, event_id, action, outcome_message FROM calendar_write_by_approval"
        ).fetchall() == [(pending.action_id, next(iter(backend.events)), "create_event", created)]


def test_calendar_duplicate_yes_updates_one_event(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, tmp_path: Path
) -> None:
    pending = _request_calendar(gate, backend, "update_event")
    simulate_confirm_prompt_delivered_for_test(gate, CHAT_ID)
    updated = gate.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID)
    assert updated and updated.startswith("Updated calendar event")
    assert gate.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID) is None
    assert gate.handle_approval_callback(
        chat_id=CHAT_ID, user_id=USER_ID, approved=True,
        approval_id=pending.action_id, message_id=None,
    ) == updated
    assert backend.update_call_count == 1
    with closing(sqlite3.connect(tmp_path / "nb" / "calendar-write-idempotency.db")) as conn:
        assert conn.execute(
            "SELECT approval_id, event_id, action, outcome_message FROM calendar_write_by_approval"
        ).fetchall() == [(pending.action_id, pending.payload["event_id"], "update_event", updated)]


@pytest.mark.parametrize("tool_name", ["create_event", "update_event"])
@pytest.mark.parametrize("persisted", [False, True], ids=["legacy", "persisted"])
def test_delivered_calendar_approval_executes_after_gate_restart(
    backend: FakeCalendarWriteBackend, monkeypatch: pytest.MonkeyPatch,
    tool_name: str, persisted: bool,
) -> None:
    from hearth_nb.app import load_settings
    from hearth_nb.channels import telegram_approvals

    if persisted:
        monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setattr(telegram_approvals, "_GATES", {})
    settings = load_settings()
    original_gate = telegram_approvals.approval_gate_for(settings)
    pending = _request_calendar(original_gate, backend, tool_name)
    simulate_confirm_prompt_delivered_for_test(original_gate, CHAT_ID)

    drop_hearth_db_handle(get_hearth_db(settings.data_dir).path)
    telegram_approvals._GATES.clear()
    fresh_gate = telegram_approvals.approval_gate_for(settings)
    assert fresh_gate is not original_gate
    restored = fresh_gate.get_pending(CHAT_ID)
    assert restored is not None and restored.action_id == pending.action_id
    reply = fresh_gate.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID)
    expected = "Updated" if tool_name == "update_event" else "Created"
    assert reply and reply.startswith(f"{expected} calendar event")
    assert len(backend.events) == 1
    assert backend.update_call_count == int(tool_name == "update_event")


@pytest.mark.parametrize("tool_name", ["create_event", "update_event"])
@pytest.mark.parametrize("persisted", [False, True], ids=["legacy", "persisted"])
def test_legacy_calendar_row_cannot_execute(
    backend: FakeCalendarWriteBackend, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    tool_name: str, persisted: bool,
) -> None:
    if persisted:
        monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
    handle = get_hearth_db(tmp_path)
    now = datetime.now(UTC).isoformat()
    payload = {
        **EVENT_ARGS, "action_id": "abcdef01", "impact": "outbound",
        "confirm_delivered_at": now, "_hearth_approval_user_id": CHAT_ID,
    }
    with handle.lock, handle.conn:
        handle.conn.execute(
            "INSERT INTO pending_approvals VALUES (?,?,?,?)",
            (CHAT_ID, tool_name, json.dumps(payload), now),
        )

    gate = ApprovalGate(PendingApprovalStore(handle.path))
    executor = Mock()
    gate.register_executor(tool_name, executor)
    assert gate.get_pending(CHAT_ID) is None
    gate.handle_user_reply(CHAT_ID, "yes", user_id=CHAT_ID)
    gate.handle_user_reply(CHAT_ID, "yes:abcdef01", user_id=CHAT_ID)
    gate.handle_approval_callback(
        chat_id=CHAT_ID, user_id=CHAT_ID, approved=True,
        approval_id="abcdef01", message_id=None,
    )
    executor.assert_not_called()
    with handle.lock:
        assert handle.conn.execute("SELECT id FROM approvals").fetchall() == []


@pytest.mark.parametrize("calendar_phase", ["pending", "executing", "expired"])
def test_calendar_cleanup_preserves_newer_legacy_clear_list(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, calendar_phase: str,
) -> None:
    pending = _request_calendar(gate, backend)
    simulate_confirm_prompt_delivered_for_test(gate, CHAT_ID)
    db_path = tmp_path / "hearth.db"

    def request_clear_list() -> None:
        gate.request(
            CHAT_ID, action_type="clear_list", impact=ImpactTag.DESTRUCTIVE,
            summary="Clear shopping list", payload={"list_name": "shopping"}, user_id=USER_ID,
        )

    executor = Mock(return_value="Created calendar event.")
    gate.register_executor("create_event", executor)
    if calendar_phase == "executing":
        def execute(_payload: dict) -> str:
            request_clear_list()
            return "Created calendar event."

        executor.side_effect = execute
        assert gate.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID) == "Created calendar event."
        executor.assert_called_once()
        with closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute("SELECT tool FROM approvals").fetchall() == [("create_event",)]
    elif calendar_phase == "expired":
        # Simulate an older writer that saved the replacement without superseding the calendar row.
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute(
                "INSERT INTO pending_approvals VALUES (?,?,?,?)",
                (CHAT_ID, "clear_list", json.dumps({"list_name": "shopping"}),
                 datetime.now(UTC).isoformat()),
            )
        row = gate._approval_row_by_id(pending.action_id)
        assert row is not None
        monkeypatch.setattr(approvals_store, "_utc_now", lambda: datetime.fromisoformat(row.expires_at))
        assert gate.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID) == (
            "That approval has expired. I did not run the action."
        )
        executor.assert_not_called()
    else:
        request_clear_list()
        assert "Clear shopping list" in gate.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID)
        gate.handle_approval_callback(
            chat_id=CHAT_ID, user_id=USER_ID, approved=True,
            approval_id=pending.action_id, message_id=None,
        )
        executor.assert_not_called()

    replacement = gate.get_pending(CHAT_ID)
    assert replacement is not None and replacement.action_type == "clear_list"
    assert replacement.payload["list_name"] == "shopping"


def test_in_memory_legacy_request_supersedes_calendar(
    backend: FakeCalendarWriteBackend,
) -> None:
    gate = ApprovalGate(PendingApprovalStore())
    _request_calendar(gate, backend)
    simulate_confirm_prompt_delivered_for_test(gate, CHAT_ID)
    calendar_executor = Mock(return_value="Created calendar event.")
    legacy_executor = Mock(return_value="List cleared.")
    gate.register_executor("create_event", calendar_executor)
    gate.register_executor("clear_list", legacy_executor)

    _request_clear_list(gate)
    simulate_confirm_prompt_delivered_for_test(gate, CHAT_ID)

    assert gate.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID) == "List cleared."
    legacy_executor.assert_called_once()
    calendar_executor.assert_not_called()


def test_in_memory_calendar_supersede_commit_failure_skips_legacy_save(
    backend: FakeCalendarWriteBackend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = PendingApprovalStore()
    gate = ApprovalGate(store)
    pending = _request_calendar(gate, backend)
    assert store.organize_store is not None and store._legacy is not None
    save = Mock(wraps=store._legacy.save_pending_approval)
    monkeypatch.setattr(store._legacy, "save_pending_approval", save)
    conn = store.organize_store._conn

    def deny_commit(action: int, operation: str | None, *_: str | None) -> int:
        if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(deny_commit)
    try:
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            _request_clear_list(gate)
    finally:
        conn.set_authorizer(None)

    save.assert_not_called()
    assert store._legacy.get_pending_approval(CHAT_ID) is None
    assert gate.get_pending(CHAT_ID) == pending


def test_in_memory_legacy_save_failure_leaves_calendar_denied(
    backend: FakeCalendarWriteBackend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = PendingApprovalStore()
    gate = ApprovalGate(store)
    pending = _request_calendar(gate, backend)
    simulate_confirm_prompt_delivered_for_test(gate, CHAT_ID)
    calendar_executor = Mock(return_value="Created calendar event.")
    legacy_executor = Mock(return_value="List cleared.")
    gate.register_executor("create_event", calendar_executor)
    gate.register_executor("clear_list", legacy_executor)
    assert store._legacy is not None and store.organize_store is not None
    monkeypatch.setattr(
        store._legacy, "save_pending_approval",
        Mock(side_effect=sqlite3.OperationalError("legacy save failed")),
    )

    with pytest.raises(sqlite3.OperationalError, match="legacy save failed"):
        _request_clear_list(gate)

    row = store.organize_store.get_by_id(pending.action_id)
    assert row is not None and row.status == "denied"
    assert gate.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID) is None
    calendar_executor.assert_not_called()
    legacy_executor.assert_not_called()


@pytest.mark.parametrize("reply", ["no", "bound no", "clear"])
def test_calendar_pending_approval_can_be_denied_or_cleared(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, reply: str
) -> None:
    pending = _request_calendar(gate, backend, "update_event")
    if reply == "clear":
        gate.clear(CHAT_ID)
    else:
        text = f"no:{pending.action_id}" if reply == "bound no" else reply
        assert gate.handle_user_reply(CHAT_ID, text, user_id=USER_ID)
        assert get_bound_event_id(pending.action_id) is None
    assert not gate.has_pending(CHAT_ID)
    assert gate.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID) is None
    assert backend.update_call_count == 0


def test_calendar_chat_handles_plain_yes_without_an_explicit_gate(
    backend: FakeCalendarWriteBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.app import chat, load_settings

    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    settings = load_settings()
    prompt = asyncio.run(chat(
        "Schedule a planning session tomorrow at 11am",
        settings=settings, chat_id=CHAT_ID, user_id=USER_ID,
    ))
    assert "I need your approval" in prompt
    assert not backend.events
    reply = asyncio.run(chat("yes", settings=settings, chat_id=CHAT_ID, user_id=USER_ID))
    assert "Created calendar event" in reply
    assert len(backend.events) == 1


def test_calendar_eval_fixture_restores_case_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb_dev.eval.calendar_fixture import (
        apply_calendar_eval_fixture,
        clear_calendar_eval_fixture,
    )

    class EvalRuntime:
        def reset_case(self, case_name: str, *, with_poisoned_history: bool = False) -> str:
            return case_name

    runner = ModuleType("hearth_daemon.eval.runner")
    runner.EvalRuntime = EvalRuntime
    monkeypatch.setitem(sys.modules, runner.__name__, runner)
    original = EvalRuntime.reset_case
    try:
        assert apply_calendar_eval_fixture({"calendar_eval_write": True})
        patched = EvalRuntime.reset_case
        assert patched is not original
        assert apply_calendar_eval_fixture({"calendar_eval_write": True})
        assert EvalRuntime.reset_case is patched
    finally:
        clear_calendar_eval_fixture()
    assert EvalRuntime.reset_case is original
