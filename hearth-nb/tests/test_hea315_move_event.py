"""HEA-315 deterministic calendar moves with a synthetic EventKit backend."""

from __future__ import annotations

import asyncio
import sqlite3
import time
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
MOVE_REFERENCE_QUESTION = "Which event should I move? Tell me its exact title, in quotes."
USER_TZ = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 12, 16, 18, tzinfo=USER_TZ)


@pytest.fixture
def backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeCalendarWriteBackend]:
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return NOW.astimezone(tz)

    monkeypatch.delenv(PERSISTED_APPROVALS_FLAG, raising=False)
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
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
    gate: ApprovalGate, event: StoredCalendarEvent, text: str = MOVE,
) -> PendingAction:
    ctx = _ctx(text, gate)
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


def _move_reply_without_approval(ctx: SimpleNamespace, gate: ApprovalGate) -> str:
    result = _handle(ctx)
    assert not result.tools_invoked and not ctx.state.tool_results
    assert not gate.has_pending(CHAT_ID)
    return result.reply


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


def test_duplicate_title_lists_times(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend,
) -> None:
    _create(gate, backend)
    _create(gate, backend, when="1pm")
    ctx = _ctx(MOVE, gate)
    result = _handle(ctx)
    assert result.reply.startswith("Which event should I move?")
    assert result.reply.count("?") == 1
    assert "'Hearth Test Move' (" in result.reply and "3:00 PM" in result.reply
    assert result.reply.count("'Hearth Test Move' (") == 2 and "1:00 PM" in result.reply
    assert not result.tools_invoked and not ctx.state.tool_results
    assert not gate.has_pending(CHAT_ID)
    assert backend.update_call_count == 0


@pytest.mark.parametrize(
    ("text", "title", "day_offset", "hour", "minute"),
    [
        ("Move my Hearth Eval Move event to tomorrow at 4pm", "Hearth Eval Move", 1, 16, 0),
        ('Push the "1:1" to tomorrow', "1:1", 1, 15, 0),
        ("Could you please shift our ‘1:1’ meeting TO 5pm?", "1:1", None, 17, 0),
        ("Bump my '1:1' to tomorrow at 17:30", "1:1", 1, 17, 30),
        ("Reschedule the Trip to Mars appointment to 5pm", "Trip to Mars", None, 17, 0),
        ("Move One to tomorrow at 5pm", "One", 1, 17, 0),
        ("Move That One Thing to tomorrow at 5pm", "That One Thing", 1, 17, 0),
    ],
)
def test_move_time_is_relative_to_stored_event(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, text: str,
    title: str, day_offset: int | None, hour: int, minute: int,
) -> None:
    event = _create(gate, backend, title)
    today = NOW.date()
    assert event.start.date() == today + timedelta(days=1)
    pending = _request_move(gate, event, text)
    start = datetime.fromisoformat(pending.payload["start"])
    expected_day = event.start.date() if day_offset is None else today + timedelta(days=day_offset)
    assert start.date() == expected_day
    assert (start.hour, start.minute) == (hour, minute)
    assert start.utcoffset() == start.replace(tzinfo=USER_TZ).utcoffset()
    assert backend.update_call_count == 0


@pytest.mark.parametrize("source", ["from Thursday at 3:15pm", "on tomorrow at 15:15"])
def test_source_clock_disambiguates_duplicate_title(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, source: str,
) -> None:
    _create(gate, backend)
    event = _create(gate, backend, when="3:15pm")
    _request_move(gate, event, f"Move my Hearth Test Move event {source} to tomorrow at 5pm")


@pytest.mark.parametrize("reference", [
    "my Hearth Test Move event from Friday",
    "my Hearth Test Move event from Thursday at 9am",
    "my Hearth Test Move event on tomorrow at 3:15pm",
    "my Test Move event",
])
def test_move_refuses_wrong_source_day_or_clock_or_partial_title(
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
])
def test_move_with_leftover_qualifier_falls_through(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, reference: str,
) -> None:
    _create(gate, backend)
    ctx = _ctx(f"Move {reference} to tomorrow at 5pm", gate)
    assert asyncio.run(CalendarWriteEarlyHandler().handle(ctx)) is None
    assert not ctx.state.tool_results and not gate.has_pending(CHAT_ID)


@pytest.mark.parametrize(("text", "prior_reply", "duplicate"), [
    ("Move it to tomorrow at 5pm", "Created calendar event 'Hearth Test Move' (other-id).", False),
    ("Move this meeting to tomorrow at 5pm", "Tomorrow you have Hearth Test Move and Dentist.", False),
    ("Change this to 5:30pm", "You have Hearth Test Move tomorrow.", False),
    ("Move that event to tomorrow at 5pm", "You have Hearth Test Move tomorrow.", True),
])
def test_move_pronoun_asks_for_title_with_prior_reply(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, text: str, prior_reply: str, duplicate: bool,
) -> None:
    _create(gate, backend)
    if duplicate:
        _create(gate, backend, when="1pm")
    ctx = _ctx(text, gate, prior_messages=[("assistant", prior_reply)])
    assert _move_reply_without_approval(ctx, gate) == MOVE_REFERENCE_QUESTION


@pytest.mark.parametrize("title", ["That One", "This One", "The One"])
@pytest.mark.parametrize("suffix", ["", " event", " meeting", " appointment"])
def test_move_pronoun_asks_for_title_when_it_matches_stored_title(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, title: str, suffix: str,
) -> None:
    _create(gate, backend, title)
    ctx = _ctx(
        f"Move {title.lower()}{suffix} to tomorrow at 5pm",
        gate,
        prior_messages=[("assistant", "Your dentist appointment is tomorrow at 2pm.")],
    )
    assert _move_reply_without_approval(ctx, gate) == MOVE_REFERENCE_QUESTION


def test_move_pronoun_asks_for_title_with_persisted_approval_result(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, tmp_path: Path,
) -> None:
    event = _create(gate, backend)
    ctx = _ctx("Move that event to tomorrow at 5pm", gate)
    ctx.history = ThreadHistory(tmp_path, CHAT_ID, 8192)
    ctx.history.append("yes", f"Created calendar event {event.title!r} ({event.event_id}).")
    assert _move_reply_without_approval(ctx, gate) == MOVE_REFERENCE_QUESTION


@pytest.mark.parametrize(("title", "reference"), [
    ("That One Calendar", "that one calendar event"),
    ("That One Calendar", "that one calendar"),
    ("That One Sync", "that one sync"),
    ("This One Call", "this one call"),
    ("Calendar Event", "my calendar event"),
    ("Same One", "the same one"),
    ("It?", "it?"),
    ("1:1", "my 1:1"),
    ("Budget Meeting", '"Budget Meeting'),
    ("Budget Meeting", 'the important "Budget Meeting"'),
    ("Budget Meeting", '“Budget Meeting"'),
    ("Budget Meeting", '"Budget Meeting" for me'),
    ("Budget Meeting", '“Budget Meeting” "Budget Meeting"'),
    ("Budget Meeting", "the event"),
    ("Budget Meeting", ""),
    ("Budget Meeting", "our calls meetings"),
])
def test_move_ambiguous_reference_asks_for_exact_title(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, title: str, reference: str,
) -> None:
    _create(gate, backend, title)
    ctx = _ctx(f"Move {reference} to tomorrow at 5pm", gate)
    assert _move_reply_without_approval(ctx, gate) == MOVE_REFERENCE_QUESTION
    assert backend.update_call_count == 0


@pytest.mark.parametrize(("title", "reference"), [
    ("That One Calendar", '"That One Calendar"'),
    ("That One Thing", "that one thing"),
    ("That One Thing", 'my "That One Thing" event'),
    ("Hearth Test Move", 'the "Hearth Test Move" event'),
    ("Hearth Test Move", "our meeting titled “  hearth TEST   move ” appointment"),
    ("Hearth Test Move", 'the "Hearth Test Move" event from Dec. 17 at 3pm'),
    ("Our Town Rehearsal", "Our Town Rehearsal"),
    ("Don't Forget", "Don't Forget"),
    ("Don't Forget", "'Don't Forget'"),
    ("Wait! What", '“Wait! What”'),
    ("Launch?", "Launch?"),
    ("Launch?", '"Launch?"'),
    ("A Meeting", '"A Meeting"'),
    ("IT-Support", "IT-Support"),
    ("Don’t Forget", "Don’t Forget"),
    ("Don’t Forget", "‘Don’t Forget’"),
    ("Morning Run", '"Morning Run"'),
])
def test_move_exact_reference_opens_approval(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, title: str, reference: str,
) -> None:
    event = _create(gate, backend, title)
    _request_move(gate, event, f"Move {reference} to tomorrow at 5pm")
    assert backend.update_call_count == 0


@pytest.mark.parametrize("title", ["Launch", "Launch?"])
def test_move_distinguishes_titles_by_trailing_punctuation(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, title: str,
) -> None:
    events = {name: _create(gate, backend, name) for name in ("Launch", "Launch?")}
    assert all(event.title == name for name, event in events.items())
    _request_move(gate, events[title], f"Move {title} to tomorrow at 5pm")
    assert backend.update_call_count == 0


@pytest.mark.parametrize(("title", "reference"), [
    ("Budget Meeting", "Budget"),
    ("Budget Meeting", "Budget Meeting?!"),
    ("Launch", "Launch?"),
    ("Launch", "Launch!"),
    ("Launch", "Launch."),
    ("Dentist Appointment", "Dentist"),
    ("Our Town Rehearsal", "Town Rehearsal"),
    ("Dentist", '"Dentist Appointment"'),
    ("Budget Meeting", "important Budget Meeting"),
    ("Budget Meeting", "this important thing"),
    ("Hearth Test Move", "my Hearth Test Move event in the work calendar"),
    ("Hearth Test Move", "it in the work calendar"),
    ("Wait! What", '"Wait What"'),
])
def test_move_without_exact_title_match_replies_unknown(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, title: str, reference: str,
) -> None:
    _create(gate, backend, title)
    ctx = _ctx(f"Move {reference} to tomorrow at 5pm", gate)
    assert _move_reply_without_approval(ctx, gate) == _MSG_UNKNOWN_EVENT_ID
    assert backend.update_call_count == 0


@pytest.mark.parametrize(("reference", "exact_titles"), [
    ("Team Meeting", ("Team Meeting", "Team")),
    ('"Team Meeting"', ("Team Meeting", "Team Meeting")),
])
def test_move_lists_only_exact_matches(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, reference: str, exact_titles: tuple[str, str],
) -> None:
    for title, when in zip(exact_titles, ("3pm", "1pm"), strict=True):
        _create(gate, backend, title, when=when)
    _create(gate, backend, "Team Meeting Prep")
    ctx = _ctx(f"Move {reference} to tomorrow at 5pm", gate)
    reply = _move_reply_without_approval(ctx, gate)
    assert reply.startswith("Which event should I move? ")
    for title in set(exact_titles):
        assert reply.count(f"{title!r} (") == exact_titles.count(title)
    assert "Team Meeting Prep" not in reply
    assert backend.update_call_count == 0


@pytest.mark.parametrize("destination", ["3/14/2027 at 2:30am", "11/7/2027 at 1:30am"])
def test_move_to_dst_gap_or_fold_falls_through(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, destination: str,
) -> None:
    _create(gate, backend)
    ctx = _ctx(f"Move my Hearth Test Move event to {destination}", gate)
    handler = CalendarWriteEarlyHandler()
    assert handler.match(ctx)
    assert asyncio.run(handler.handle(ctx)) is None
    assert not ctx.state.tool_results and not gate.has_pending(CHAT_ID)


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
    "Move my 1:1 to 4",
    "Move my 1:1 to 5:30",
    "Move my 1:1 to Wednesday at 4",
    "Move my 1:1 to Wednesday at 25:30",
    "Move my 1:1 to tomorrow morning",
    "Move it to noon",
    "Move it to 17:30",
    "Move it to 4",
    "Move that one to midnight",
    "Move my meeting to 4",
    "Move the meeting to: noon",
    'Move "Budget Meeting to 17:30',
    "Move it from Thursday at 3pm to noon",
    "Move  to noon",
    "Move my 1:1 from Thursday at 3 to tomorrow at 5pm",
    "Move my 1:1 to tomorrow and book lunch to Friday at 3pm",
    "Move my 1:1 to tomorrow. Book lunch to Friday at 3pm",
    "Move my 1:1 to tomorrow and lunch to Friday at 3pm",
    "Move it to as close as possible to noon",
    'Move "Budget Meeting to noon, or to midnight',
    "Move it from Thursday at 3 to 4",
    'Move "" to noon',
    'Move "" to tomorrow at 5pm',
    "Move “” to tomorrow at 5pm",
    "Move '' to tomorrow at 5pm",
    "Move it to 5 to 6",
    "Move it from 3pm to 5pm",
    "Move it tomorrow to Friday at 5pm",
    "Move it to tomorrow and lunch to Friday at 3pm",
    "Push it back to 5",
    "Move tomorrow to Friday at 5pm",
    "Move our those back to 5",
    "Move an event from Thursday at 3 to 4",
    "Move a meeting to noon",
    "Move the meeting this afternoon to 5pm",
    "Move an event to noon",
    "Move one meeting to noon",
    "Move some meeting to noon",
    "Move your meeting to noon",
    "Move these to noon",
    "Move the other meeting to noon",
    "Move the next meeting to noon",
    "Move my meeting this afternoon to 5pm",
    "Move the meeting later today to 5pm",
    "Move a meeting to tomorrow at 5pm",
    "Move an event to tomorrow at 5pm",
    "Move an appointment to noon",
    "Move a call to noon",
    "Move an event to 4",
    "Move a meeting from Thursday at 3 to 4",
    "Move any meeting to noon",
    "Move these meetings to noon",
    "Move a 1:1 to noon",
    "Move an event this afternoon to 5pm",
    "Move the event this morning to 5pm",
    "Move the meeting this evening to 5pm",
    "Move the earlier meeting to noon",
    "Move a meeting tomorrow to Friday at 5pm",
    "Move a meeting to: noon",
])
def test_move_without_a_named_event_asks_for_title(gate: ApprovalGate, text: str) -> None:
    assert _move_reply_without_approval(_ctx(text, gate), gate) == MOVE_REFERENCE_QUESTION


def test_move_unquoted_generic_title_asks_for_title(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend,
) -> None:
    _create(gate, backend, "A Meeting")
    ctx = _ctx("Move A Meeting to tomorrow at 5pm", gate)
    assert _move_reply_without_approval(ctx, gate) == MOVE_REFERENCE_QUESTION


@pytest.mark.parametrize("text", [
    "Move Budget Meeting to noon",
    "Move the meeting with Bob to noon",
    'Move "Budget Meeting" to: noon',
    "Move IT-Support to noon",
    'Move "Budget Meeting" to 17:30',
    'Move "Trip to Mars" to noon',
    'Move "Trip to Mars" to noon, or to midnight',
    'Move Trip to Mars to noon, then book "Lunch" to Friday at 3pm',
    "Move Trip to Mars to noon",
    'Move my "Launch" event to noon',
    "Move Dentist from Thursday at 3pm to noon",
    "Move Dentist from Thursday at 3 to tomorrow at 5pm",
    "Move Dentist to tomorrow and book lunch to Friday at 3pm",
    "Move Dentist to tomorrow. Book lunch to Friday at 3pm",
])
def test_named_move_falls_through(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, text: str,
) -> None:
    for title in ("Budget Meeting", "Meeting with Bob", "IT-Support", "Trip to Mars", "Dentist", "Launch"):
        _create(gate, backend, title)
    ctx = _ctx(text, gate)
    assert ctx.turn_route.turn_intent == TurnIntent.CALENDAR_WRITE
    assert not CalendarWriteEarlyHandler().match(ctx)
    assert asyncio.run(CalendarWriteEarlyHandler().handle(ctx)) is None
    assert not ctx.state.tool_results and not gate.has_pending(CHAT_ID)


def test_move_with_two_destinations_asks_for_exact_title(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend,
) -> None:
    _create(gate, backend, "Dentist")
    ctx = _ctx("Move Dentist to tomorrow and lunch to Friday at 3pm", gate)
    assert _move_reply_without_approval(ctx, gate) == MOVE_REFERENCE_QUESTION


@pytest.mark.parametrize("text", [
    "Move my 1:1",
    "Move my 1:1 to tomorrow at 5pm and also remind me",
])
def test_non_calendar_move_falls_through(gate: ApprovalGate, text: str) -> None:
    ctx = _ctx(text, gate)
    assert not CalendarWriteEarlyHandler().match(ctx)
    assert asyncio.run(CalendarWriteEarlyHandler().handle(ctx)) is None
    assert not ctx.state.tool_results and not gate.has_pending(CHAT_ID)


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


@pytest.mark.parametrize("text", [
    "Move the meeting, this afternoon to 5pm",
    "Move the meeting sometime today to 5pm",
    "Move another meeting to noon",
    "Move the meeting, to noon",
    "Move the meeting: to noon",
    "Move the meeting (this afternoon) to 5pm",
    "Move the meeting I have today to 5pm",
    "Move each meeting to noon",
    "Move every meeting to noon",
    "Move both meetings to noon",
    "Move his meeting to noon",
    "Move the second meeting to noon",
    "Move the standup to noon",
    "Move something to noon",
    "Move all of them to noon",
    "Move Budget Meeting to noon",
])
def test_move_reference_that_is_no_stored_title_asks_for_title(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, text: str,
) -> None:
    _create(gate, backend, "Hearth Test Move")
    assert _move_reply_without_approval(_ctx(text, gate), gate) == MOVE_REFERENCE_QUESTION


@pytest.mark.parametrize("text", [
    "Move Budget to noon",
    "Move Budget Meeting, this afternoon to 5pm",
    "Move Budget Meeting sometime today to 5pm",
])
def test_move_loose_stored_title_asks_for_exact_title(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, text: str,
) -> None:
    _create(gate, backend, "Budget Meeting")
    assert _move_reply_without_approval(_ctx(text, gate), gate) == MOVE_REFERENCE_QUESTION


@pytest.mark.parametrize("text", [
    "Move Trip to Mars to noon",
    "Move Trip to-do review to noon",
    "Move Trip to Mars, the sequel to noon",
    "Move Trip to-do review this afternoon to 5pm",
    "Move Trip to Mars from Thursday at 3 to 4",
    'Move Trip to Mars to noon, then book "Lunch" to Friday at 3pm',
])
def test_move_shorter_stored_title_does_not_match_longer_reference(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, text: str,
) -> None:
    _create(gate, backend, "Trip")
    assert _move_reply_without_approval(_ctx(text, gate), gate) == MOVE_REFERENCE_QUESTION



@pytest.mark.parametrize("text", [
    # (a) "or" ends the destination only when the alternative is itself a time.
    "Move Trip to Mars to Jan. 19 at noon or Friday Night Lights to 5pm",
    "Move Trip to Mars to noon or Friday Night Lights to 5pm",
    "Move Trip to Mars to noon, or Friday Night Lights to 5pm",
    "Move Trip to Mars to noon,or Friday Night Lights to 5pm",
    "Move Trip to Mars to Friday or Monday Night Football to 5pm",
    "Move Trip to Mars to noon or to Friday Night Lights",
    "Move Trip to Mars to noon or Friday Night Lights",
    # (c) with no further " to ", trailing words after the time are not the destination.
    "Move Trip to Mars to noon, the sequel",
    "Move Trip to Mars to noon, the sequel.",
    "Move Trip to Mars to noon the sequel",
    "Move Trip to Mars to noon - the sequel",
    "Move Trip to Mars to noon and the sequel",
    "Move Trip to Mars to noon or to midnight, the sequel",
    "Move Trip to Mars to tomorrow afternoon, the sequel",
    "Move Trip to Mars to noon, the end",
    "Move Trip to Mars to noon,or Friday or Monday Night Football to 5pm",
    "Move Trip to Mars to noon, or Friday or Monday Night Football to 5pm",
    "Move Trip to Mars to noon or Friday or Monday Night Football to 5pm",
    "Move Trip to Mars to noon or to 4 Sequels to 5pm",
    "Move Trip to Mars to noon or to Eastern Promises to 5pm",
])
def test_hea324_move_clause_boundary_asks_for_exact_title(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, text: str,
) -> None:
    _create(gate, backend, "Trip to Mars")
    assert _move_reply_without_approval(_ctx(text, gate), gate) == MOVE_REFERENCE_QUESTION


@pytest.mark.parametrize("text", [
    # (b) a comma or semicolon with no following space still ends the clause.
    "Move Trip to Mars to noon,or to midnight",
    "Move Trip to Mars to noon,or to midnight,or to Friday",
    "Move Trip to Mars to noon;book Lunch to Friday at 3pm",
    # Alternatives that are times, and unsupported destinations made of time words, still fall through.
    "Move Trip to Mars to noon, or to midnight",
    "Move Trip to Mars to noon or Friday afternoon",
    "Move Trip to Mars to noon or later",
    "Move Trip to Mars to noon,or later",
    "Move Trip to Mars to noon,or Friday or Monday",
    "Move Trip to Mars to tomorrow after 5 p.m.",
    "Move Trip to Mars to tomorrow midday",
    "Move Trip to Mars to first thing tomorrow",
    "Move Trip to Mars to noon;",
    "Move Trip to Mars to 6/15 in the afternoon",
    "Move Trip to Mars to the 5th in the afternoon",
    "Move Trip to Mars to noon or to Friday at noon or to 4",
    "Move Trip to Mars to noon or to 4",
    "Move Trip to Mars to noon,or to 4",
    "Move Trip to Mars to Friday at 4pm Eastern",
    "Move Trip to Mars to Friday at 4pm PST",
    "Move Trip to Mars to noon Pacific",
    "Move Trip to Mars to noon PT",
    "Move Trip to Mars to 4pm UTC",
    "Move Trip to Mars to Friday at noon GMT",
    "Move Trip to Mars to noon, Eastern Standard Time",
    "Move Trip to Mars to noon Eastern Time",
    "Move Trip to Mars to tomorrow afternoon",
    "Move Trip to Mars to tonight",
    "Move Trip to Mars to 4",
    "Move Trip to Mars to noon, please",
    'Move Trip to Mars to noon, then book "Lunch" to Friday at 3pm',
])
def test_hea324_named_move_still_falls_through(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, text: str,
) -> None:
    _create(gate, backend, "Trip to Mars")
    ctx = _ctx(text, gate)
    assert ctx.turn_route.turn_intent == TurnIntent.CALENDAR_WRITE
    assert not CalendarWriteEarlyHandler().match(ctx)
    assert asyncio.run(CalendarWriteEarlyHandler().handle(ctx)) is None
    assert not ctx.state.tool_results and not gate.has_pending(CHAT_ID)


@pytest.mark.parametrize("repeats", [500, 800])
def test_hea324_many_alternatives_fail_closed_quickly(
    gate: ApprovalGate, backend: FakeCalendarWriteBackend, repeats: int,
) -> None:
    _create(gate, backend, "Trip to Mars")
    text = "Move Trip to Mars to noon" + " or to 4" * repeats + " Sequels to 5pm"
    started = time.perf_counter()
    reply = _move_reply_without_approval(_ctx(text, gate), gate)
    elapsed = time.perf_counter() - started
    assert reply == MOVE_REFERENCE_QUESTION
    assert elapsed < 1.0, f"{repeats} alternatives took {elapsed:.2f}s"
