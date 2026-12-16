"""HEA-315 deterministic calendar moves with a synthetic EventKit backend."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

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
from hearth_nb.calendar_event_registry import StoredCalendarEvent, get_stored_calendar_event
from hearth_nb.calendar_write import (
    _MSG_UNKNOWN_EVENT_ID,
    FakeCalendarWriteBackend,
    reset_calendar_write_backend_for_tests,
    set_calendar_write_backend_for_tests,
)
from hearth_nb.calendar_write_idempotency import get_bound_event_id
from hearth_nb.intent_router import TurnIntent, route_from_intent
from hearth_nb.thread_history import ThreadHistory
from hearth_nb.tools.calendar_write import CreateEventTool, UpdateEventTool
from hearth_nb.tools.gated import ApprovalGatedTool
from hearth_nb.turn.handlers.calendar_write_early import CalendarWriteEarlyHandler
from hearth_nb.turn.protocol import HandlerResult

CHAT_ID = "315"
USER_ID = "316"
MOVE = "Move my Hearth Test Move event to Wednesday at 4pm"
USER_TZ = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 12, 16, 18, tzinfo=USER_TZ)


@pytest.fixture
def backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeCalendarWriteBackend]:
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return NOW.astimezone(tz)

    monkeypatch.delenv(PERSISTED_APPROVALS_FLAG, raising=False)
    monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("hearth_nb.reminders.runtime.default_user_timezone", lambda: USER_TZ.key)
    monkeypatch.setattr("hearth_nb.calendar_write.datetime", FixedDateTime)
    monkeypatch.setattr("hearth_nb.turn.handlers.calendar_write_early.datetime", FixedDateTime)
    fake = FakeCalendarWriteBackend()
    set_calendar_write_backend_for_tests(fake)
    token = bind_approval_user_id(USER_ID)
    try:
        yield fake
    finally:
        _APPROVAL_USER_ID.reset(token)
        reset_calendar_write_backend_for_tests()


@pytest.fixture
def gate(tmp_path: Path, backend: FakeCalendarWriteBackend) -> ApprovalGate:
    return ApprovalGate(PendingApprovalStore(tmp_path / "hearth.db"))


def _ctx(text: str, gate: ApprovalGate, *, prior_messages: list[tuple[str, str]] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        user_text=text,
        model_user_text=None,
        doc_view=None,
        file_context=None,
        history=None,
        prior_messages=prior_messages,
        turn_route=route_from_intent(text),
        registry={
            tool.name: ApprovalGatedTool(tool, gate=gate, chat_id=CHAT_ID, impact=ImpactTag.OUTBOUND)
            for tool in (CreateEventTool(), UpdateEventTool())
        },
        state=SimpleNamespace(tool_results=[]),
        tracing_hook=Mock(),
    )


def _handle(ctx: SimpleNamespace) -> HandlerResult:
    handler = CalendarWriteEarlyHandler()
    assert ctx.turn_route.turn_intent == TurnIntent.CALENDAR_WRITE
    assert handler.match(ctx)
    result = asyncio.run(handler.handle(ctx))
    assert result is not None
    return result


def _create(gate: ApprovalGate, backend: FakeCalendarWriteBackend, title: str = "Hearth Test Move",
            when: str = "3pm") -> StoredCalendarEvent:
    before = set(backend.events)
    result = _handle(_ctx(f"Add an event called {title} tomorrow at {when}", gate))
    assert result.tools_invoked == ["create_event"]
    assert set(backend.events) == before
    simulate_confirm_prompt_delivered_for_test(gate, CHAT_ID, reply=result.reply)
    reply = gate.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID)
    assert reply and reply.startswith("Created calendar event")
    event_id, = backend.events.keys() - before
    event = get_stored_calendar_event(event_id)
    assert event is not None
    return event


def _request_move(
    gate: ApprovalGate, event: StoredCalendarEvent, text: str = MOVE, *, previous_reply: str | None = None,
) -> PendingAction:
    ctx = _ctx(text, gate, prior_messages=[("assistant", previous_reply)] if previous_reply else None)
    result = _handle(ctx)
    assert "I'll move" in result.reply and "yes" in result.reply
    assert "APPROVAL_REQUIRED" not in result.reply
    assert result.tools_invoked == ["update_event"]
    record, = ctx.state.tool_results
    assert (record.name, record.status, record.source) == (
        "update_event", "approval_required", "deterministic_calendar",
    )
    ctx.tracing_hook.record_deterministic_tool.assert_called_once_with("update_event", result=record.content)
    pending = gate.get_pending(CHAT_ID)
    assert pending is not None and pending.action_type == "update_event"
    assert get_bound_event_id(pending.action_id) == event.event_id
    return pending


def test_named_move_writes_once_and_only_after_yes(gate: ApprovalGate, backend: FakeCalendarWriteBackend) -> None:
    event = _create(gate, backend)
    pending = _request_move(gate, event)
    assert backend.update_call_count == 0
    assert get_stored_calendar_event(event.event_id) == event

    simulate_confirm_prompt_delivered_for_test(gate, CHAT_ID)
    reply = gate.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID)
    assert reply and reply.startswith("Updated calendar event")
    moved = get_stored_calendar_event(event.event_id)
    assert moved is not None
    assert moved.start.date() == NOW.date() + timedelta(weeks=1)
    assert (moved.start.hour, moved.start.minute) == (16, 0)
    assert moved.end - moved.start == event.end - event.start
    assert backend.update_call_count == 1

    assert gate.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID) is None
    assert gate.handle_approval_callback(
        chat_id=CHAT_ID, user_id=USER_ID, approved=True, approval_id=pending.action_id, message_id=None,
    ) == reply
    assert backend.update_call_count == 1


@pytest.mark.parametrize("existing_title", [None, "Hearth Test Movement"])
def test_unknown_event_refuses_without_approval(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, existing_title: str | None,
) -> None:
    if existing_title:
        _create(gate, backend, existing_title)
    ctx = _ctx(MOVE, gate)
    result = _handle(ctx)
    assert result.reply == _MSG_UNKNOWN_EVENT_ID
    assert not result.tools_invoked and not ctx.state.tool_results
    assert not gate.has_pending(CHAT_ID)
    assert backend.update_call_count == 0


@pytest.mark.parametrize("reference", ["it", "that event"])
def test_ambiguous_reference_lists_titles_and_times(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, reference: str,
) -> None:
    _create(gate, backend)
    _create(gate, backend, "Hearth Test Lunch", "1pm")
    ctx = _ctx(f"Move {reference} to tomorrow at 5pm", gate)
    result = _handle(ctx)
    assert result.reply.startswith("Which event should I move?")
    assert result.reply.count("?") == 1
    assert "'Hearth Test Move' (" in result.reply and "3:00 PM" in result.reply
    assert "'Hearth Test Lunch' (" in result.reply and "1:00 PM" in result.reply
    assert not result.tools_invoked and not ctx.state.tool_results
    assert not gate.has_pending(CHAT_ID)
    assert backend.update_call_count == 0


@pytest.mark.parametrize(
    ("text", "title", "day_offset", "hour", "minute"),
    [
        ("Move it to tomorrow at 5pm", "Hearth Test Move", 1, 17, 0),
        ("Move my Hearth Eval Move event to tomorrow at 4pm", "Hearth Eval Move", 1, 16, 0),
        ("Move my Hearth Test Move event on Thursday at 3pm to tomorrow at 5pm", "Hearth Test Move", 1, 17, 0),
        ("Push the 1:1 to tomorrow", "1:1", 1, 15, 0),
        ("Could you please shift our 1:1 meeting TO 5pm?", "1:1", None, 17, 0),
        ("Bump my 1:1 to tomorrow at 17:30", "1:1", 1, 17, 30),
        ("Change this to 5:30pm", "1:1", None, 17, 30),
        ("Reschedule the Trip to Mars appointment to 5pm", "Trip to Mars", None, 17, 0),
    ],
)
def test_move_time_is_relative_to_stored_event(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, text: str,
    title: str, day_offset: int | None, hour: int, minute: int,
) -> None:
    event = _create(gate, backend, title)
    today = NOW.date()
    assert event.start.date() == today + timedelta(days=1)
    pending = _request_move(gate, event, text, previous_reply=f"You have {title} tomorrow.")
    start = datetime.fromisoformat(pending.payload["start"])
    expected_day = event.start.date() if day_offset is None else today + timedelta(days=day_offset)
    assert start.date() == expected_day
    assert (start.hour, start.minute) == (hour, minute)
    assert start.utcoffset() == start.replace(tzinfo=USER_TZ).utcoffset()
    assert backend.update_call_count == 0


@pytest.mark.parametrize("reference", ["my Hearth Test Move event from Friday", "my Test Move event"])
def test_move_refuses_wrong_source_day_or_partial_title(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, reference: str,
) -> None:
    _create(gate, backend)
    result = _handle(_ctx(f"Move {reference} to tomorrow at 5pm", gate))
    assert result.reply == _MSG_UNKNOWN_EVENT_ID
    assert not result.tools_invoked and not gate.has_pending(CHAT_ID)


@pytest.mark.parametrize("reference", [
    "my Hearth Test Move event from Friday morning",
    "my Hearth Test Move event Friday on Thursday",
    "my Hearth Test Move event Thursday 3pm",
    "my Hearth Test Move event in the work calendar",
    "it in the work calendar",
])
def test_move_with_leftover_qualifier_falls_through(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, reference: str,
) -> None:
    _create(gate, backend)
    ctx = _ctx(f"Move {reference} to tomorrow at 5pm", gate)
    assert asyncio.run(CalendarWriteEarlyHandler().handle(ctx)) is None
    assert not ctx.state.tool_results and not gate.has_pending(CHAT_ID)


@pytest.mark.parametrize("prior_messages", [
    None,
    [("user", "Hearth Test Move"), ("assistant", "You have a dentist appointment tomorrow.")],
    [("assistant", "You have Hearth Test Move tomorrow."), ("assistant", "Your next event is Dentist.")],
    [("assistant", "Created calendar event 'Hearth Test Move Followup' (other-id).")],
])
def test_single_event_pronoun_requires_latest_assistant_mention(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, prior_messages: list[tuple[str, str]] | None,
) -> None:
    _create(gate, backend)
    ctx = _ctx("Move it to tomorrow at 5pm", gate, prior_messages=prior_messages)
    assert asyncio.run(CalendarWriteEarlyHandler().handle(ctx)) is None
    assert not ctx.state.tool_results and not gate.has_pending(CHAT_ID)


def test_move_pronoun_can_use_persisted_approval_result(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, tmp_path: Path,
) -> None:
    event = _create(gate, backend)
    ctx = _ctx("Move that event to tomorrow at 5pm", gate)
    ctx.history = ThreadHistory(tmp_path, CHAT_ID, 8192)
    ctx.history.append("yes", f"Created calendar event {event.title!r} ({event.event_id}).")
    result = _handle(ctx)
    assert result.tools_invoked == ["update_event"]
    pending = gate.get_pending(CHAT_ID)
    assert pending is not None and get_bound_event_id(pending.action_id) == event.event_id


@pytest.mark.parametrize(("day", "month", "day_of_month"), [
    ("1/5", 1, 5), ("January 5", 1, 5), ("12/16", 12, 16), ("December 16", 12, 16),
])
def test_move_rolls_past_yearless_dates_forward(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, day: str, month: int, day_of_month: int,
) -> None:
    event = _create(gate, backend, "Dentist")
    pending = _request_move(gate, event, f"Move Dentist to {day} at 5pm")
    assert datetime.fromisoformat(pending.payload["start"]) == datetime(2027, month, day_of_month, 17, tzinfo=USER_TZ)


@pytest.mark.parametrize("day", ["today", "1/5/2026", "12/16/26"])
def test_move_to_past_destination_falls_through(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, day: str,
) -> None:
    _create(gate, backend, "Dentist")
    ctx = _ctx(f"Move Dentist to {day} at 5pm", gate)
    assert asyncio.run(CalendarWriteEarlyHandler().handle(ctx)) is None
    assert not ctx.state.tool_results and not gate.has_pending(CHAT_ID)


@pytest.mark.parametrize("text", [
    "Move it to 4",
    "Move it to 5:30",
    "Move it to Wednesday at 4",
    "Move it to Wednesday at 25:30",
    "Move it to tomorrow morning",
    "Move it",
    "Move it to tomorrow at 5pm and also remind me",
    "Move it to tomorrow and book lunch to Friday at 3pm",
    "Move it to tomorrow. Book lunch to Friday at 3pm",
    "Move it to tomorrow and lunch to Friday at 3pm",
])
def test_unresolved_or_compound_move_falls_through(gate: ApprovalGate, text: str) -> None:
    ctx = _ctx(text, gate)
    assert not CalendarWriteEarlyHandler().match(ctx)
    assert asyncio.run(CalendarWriteEarlyHandler().handle(ctx)) is None


def test_move_flag_off(gate: ApprovalGate, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _ctx(MOVE, gate)
    monkeypatch.delenv("HEARTH_NB_CALENDAR_WRITE_ENABLED")
    assert not CalendarWriteEarlyHandler().match(ctx)


def test_move_approval_is_persisted_and_expires(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    event = _create(gate, backend)
    now = approvals_store._utc_now()
    monkeypatch.setattr(approvals_store, "_utc_now", lambda: now)
    pending = _request_move(gate, event)
    simulate_confirm_prompt_delivered_for_test(gate, CHAT_ID)
    with closing(sqlite3.connect(tmp_path / "hearth.db")) as conn:
        row = conn.execute(
            "SELECT tool, user_id, status, created_at, expires_at FROM approvals WHERE id=?",
            (pending.action_id,),
        ).fetchone()
        assert row is not None and row[:3] == ("update_event", USER_ID, "pending")
        assert datetime.fromisoformat(row[4]) - datetime.fromisoformat(row[3]) == timedelta(seconds=300)
        assert conn.execute("SELECT * FROM pending_approvals").fetchall() == []

    now += timedelta(seconds=301)
    assert gate.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID) == (
        "That approval has expired. I did not run the action."
    )
    assert backend.update_call_count == 0
    assert get_stored_calendar_event(event.event_id) == event


def test_move_approval_requires_delivered_prompt_and_correct_sender(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend,
) -> None:
    event = _create(gate, backend)
    pending = _request_move(gate, event)
    assert gate.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID) == pending.payload["confirm_prompt"]
    assert backend.update_call_count == 0
    simulate_confirm_prompt_delivered_for_test(gate, CHAT_ID)
    assert gate.handle_user_reply(CHAT_ID, "yes", user_id="317") == (
        "That confirmation does not match a pending approval. I did not run anything."
    )
    assert gate.get_pending(CHAT_ID).action_id == pending.action_id
    assert backend.update_call_count == 0
    assert get_stored_calendar_event(event.event_id) == event
