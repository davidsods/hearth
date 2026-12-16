"""HEA-310 calendar approval safety with a synthetic EventKit backend."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from approval_test_helpers import simulate_confirm_prompt_delivered_for_test
from hearth_nb import approvals_store
from hearth_nb.approvals import (
    _APPROVAL_USER_ID,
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
from hearth_nb.tools.calendar_write import CreateEventTool, UpdateEventTool
from hearth_nb.tools.gated import ApprovalGatedTool

CHAT_ID = "310"
USER_ID = "311"
OTHER_USER_ID = "312"
EVENT_ARGS = {"title": "Synthetic planning session", "start": "2026-12-16T16:00:00Z"}


@pytest.fixture
def backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeCalendarWriteBackend]:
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
def test_calendar_approval_ttl_is_300s_and_expired_yes_does_not_write(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, tool_name: str,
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
        now += timedelta(seconds=301)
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
    from hearth_nb.channels.telegram_approvals import approval_gate_for

    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    settings = load_settings()
    prompt = asyncio.run(chat(
        "Schedule a planning session tomorrow at 11am",
        settings=settings, chat_id=CHAT_ID, user_id=USER_ID,
    ))
    assert "I need your approval" in prompt
    assert not backend.events
    simulate_confirm_prompt_delivered_for_test(approval_gate_for(settings), CHAT_ID, reply=prompt)
    reply = asyncio.run(chat("yes", settings=settings, chat_id=CHAT_ID, user_id=USER_ID))
    assert "Created calendar event" in reply
    assert len(backend.events) == 1
