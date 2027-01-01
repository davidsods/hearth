"""Synthetic end-to-end coverage for a calendar proposal and its approval."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from zoneinfo import ZoneInfo

import pytest

from approval_test_helpers import simulate_confirm_prompt_delivered_for_test
from hearth_nb import approvals_store
from hearth_nb.app import chat, load_settings
from hearth_nb.calendar_read import CalendarEvent, FakeCalendarBackend, set_calendar_backend_for_tests
from hearth_nb.calendar_write import FakeCalendarWriteBackend, set_calendar_write_backend_for_tests
from hearth_nb.channels import telegram_approvals
from hearth_nb.document_memory import document_memory_store
from hearth_nb.store.db import drop_hearth_db_handle, get_hearth_db
from hearth_nb.turn.handlers import calendar_early

BOOKING_FLAG = "HEARTH_NB_CALENDAR_FREE_SLOT_BOOKING_ENABLED"
LOOKUP = "Find an hour for lunch with Sam next week"
PROMPT = f"{LOOKUP} and book it"
CHAT, OWNER, OTHER = "459", "460", "461"
TZ = ZoneInfo("America/New_York")


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 6, 1, 8, tzinfo=TZ).astimezone(tz)


def _at(hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(2026, 6, 8, hour, minute, second, tzinfo=TZ)


@pytest.fixture
def lane(monkeypatch, tmp_path):
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv(BOOKING_FLAG, "1")
    monkeypatch.setenv("HEARTH_NB_CALENDAR_FREE_TIME_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_PERSISTED_APPROVALS_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_GOOGLE_CONNECT_ENABLED", "0")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_USER_TIMEZONE", TZ.key)
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setattr(calendar_early, "datetime", _Clock)
    monkeypatch.setattr(telegram_approvals, "_GATES", {})
    set_calendar_backend_for_tests(FakeCalendarBackend([
        CalendarEvent("Synthetic busy block", _at(11), _at(12, 15, 30)),
    ]))
    writes = FakeCalendarWriteBackend()
    set_calendar_write_backend_for_tests(writes)
    settings = load_settings()
    try:
        yield settings, telegram_approvals.approval_gate_for(settings), writes
    finally:
        set_calendar_backend_for_tests(None)
        set_calendar_write_backend_for_tests(None)


def _chat(lane, text, *, user_id=OWNER, trace_channel="telegram"):
    settings, _, _ = lane
    return asyncio.run(chat(text, settings=settings, chat_id=CHAT, user_id=user_id, trace_channel=trace_channel))


def _propose(lane):
    _, gate, writes = lane
    reply = _chat(lane, PROMPT)
    pending = gate.get_pending(CHAT)
    assert pending is not None and pending.action_type == "create_event"
    assert f"yes:{pending.action_id}" in reply
    assert "Lunch with Sam" in reply and "12:16 PM – 1:16 PM" in reply
    assert "Synthetic busy block" not in reply and not writes.events
    return pending, reply


def test_persists_proposal_and_only_delivered_owner_yes_books_exact_slot(lane):
    settings, gate, writes = lane
    pending, reply = _propose(lane)
    row = gate._organize_store.get_by_id(pending.action_id)
    assert row is not None and (row.status, row.user_id, row.tool) == ("pending", OWNER, "create_event")
    assert row.args["start"] == _at(12, 16).isoformat()
    assert row.args["end"] == _at(13, 16).isoformat()
    assert datetime.fromisoformat(row.expires_at) - datetime.fromisoformat(row.created_at) == timedelta(minutes=5)

    assert "I need your approval" in _chat(lane, "yes")
    assert not writes.events
    simulate_confirm_prompt_delivered_for_test(gate, CHAT, reply=reply)
    drop_hearth_db_handle(get_hearth_db(settings.data_dir).path)
    telegram_approvals._GATES.clear()
    fresh_gate = telegram_approvals.approval_gate_for(settings)
    assert fresh_gate.get_pending(CHAT).action_id == pending.action_id

    _chat(lane, f"yes:{pending.action_id}", user_id=OTHER)
    assert not writes.events
    assert "Created calendar event" in _chat(lane, "yes")
    fresh_gate.handle_user_reply(CHAT, f"yes:{pending.action_id}", user_id=OWNER)
    (event,) = writes.events.values()
    assert (event.title, event.start_local, event.end_local) == ("Lunch with Sam", _at(12, 16), _at(13, 16))
    assert not event.attendees


@pytest.mark.parametrize("decision", ["decline", "expiry"])
def test_declined_or_expired_proposal_never_writes(lane, monkeypatch, decision):
    _, gate, writes = lane
    now = datetime(2026, 6, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(approvals_store, "_utc_now", lambda: now)
    pending, reply = _propose(lane)
    simulate_confirm_prompt_delivered_for_test(gate, CHAT, reply=reply)
    if decision == "decline":
        _chat(lane, "no")
        status = "denied"
    else:
        now += timedelta(minutes=5)
        assert "expired" in _chat(lane, "yes")
        status = "expired"
    gate.handle_user_reply(CHAT, f"yes:{pending.action_id}", user_id=OWNER)
    assert gate._organize_store.get_by_id(pending.action_id).status == status
    assert not writes.events


def test_two_simultaneous_confirmations_create_one_event(lane):
    _, gate, writes = lane
    pending, reply = _propose(lane)
    simulate_confirm_prompt_delivered_for_test(gate, CHAT, reply=reply)
    ready = Barrier(2, timeout=5)

    def confirm(_):
        ready.wait()
        return gate.handle_user_reply(CHAT, f"yes:{pending.action_id}", user_id=OWNER)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(confirm, range(2)))
    assert any(result and "Created calendar event" in result for result in results)
    assert len(writes.events) == 1


def test_availability_controls_date_and_time_in_approval(lane):
    _, gate, _ = lane
    reply = _chat(lane, "Find an hour for lunch with Sam Monday next week at 1pm and schedule it")
    pending = gate.get_pending(CHAT)
    assert pending.payload["start"] == _at(13).isoformat()
    assert pending.payload["end"] == _at(14).isoformat()
    assert "1:00 PM – 2:00 PM" in reply


@pytest.mark.parametrize("date_phrase", [
    "in two weeks",
    "two weeks from today",
    "nine days from today",
    "9 days from today",
    "twenty one days from today",
    "one business day from today",
    "three months from tomorrow",
    "half a day after tomorrow",
    "nine days before Friday",
    "in 9 days",
    "in twenty one days, after lunch today",
    "today plus twenty one days",
    "the day before today",
    "the day preceding today",
    "a day after tomorrow",
    "a fortnight on from today",
    "the week after next week",
    "this coming Friday",
    "today or tomorrow",
    "tomorrow or later at 1pm",
    "on February 30",
    "",
])
def test_unresolved_booking_date_requests_clarification(lane, monkeypatch, date_phrase):
    _, gate, writes = lane

    def unexpected_calendar_lookup(*args, **kwargs):
        pytest.fail("An unresolved booking date should not query the calendar")

    monkeypatch.setattr(calendar_early, "list_events_for_query", unexpected_calendar_lookup)
    lookup = f"Find an hour for lunch with Sam {date_phrase}".rstrip()
    assert _chat(lane, f"{lookup} and book it") == "Which date should I check?"
    assert gate.get_pending(CHAT) is None and not writes.events


@pytest.mark.parametrize(("purpose", "date_phrase", "day"), [
    ("lunch with Sam", "today", 1),
    ("lunch with Sam", "the day after tomorrow", 3),
    ("lunch in New York", "next week", 8),
    ("lunch with Sam", "next week on Thursday", 11),
    ("lunch with Sam", "on Jun. 4 at 12:30", 4),
])
def test_supported_booking_date_keeps_clean_title(lane, purpose, date_phrase, day):
    _, gate, writes = lane
    _chat(lane, f"Find an hour for {purpose} {date_phrase} and book it")
    pending = gate.get_pending(CHAT)
    assert pending is not None and not writes.events
    assert pending.payload["title"] == purpose[:1].upper() + purpose[1:]
    assert datetime.fromisoformat(pending.payload["start"]).day == day


def test_unsupported_read_only_date_keeps_today_fallback(lane):
    _, gate, writes = lane
    reply = _chat(lane, "Find an hour for lunch with Sam in two weeks")
    assert "Mon Jun 1, 11:00 AM–2:00 PM" in reply
    assert gate.get_pending(CHAT) is None and not writes.events


@pytest.mark.parametrize(("busy_hours", "expected_start"), [(None, 1), ((1, 3), 180)])
def test_midnight_gap_does_not_hide_later_bookable_slot(lane, busy_hours, expected_start):
    settings, gate, writes = lane
    midnight = datetime(2026, 6, 2, tzinfo=TZ)
    events = []
    if busy_hours:
        start, end = (midnight + timedelta(hours=hour) for hour in busy_hours)
        events.append(CalendarEvent("Synthetic busy block", start, end))
    set_calendar_backend_for_tests(FakeCalendarBackend(events))
    document_memory_store(settings.data_dir).set_preference("working hours", "00:00-08:00")

    reply = _chat(lane, "Find an hour tomorrow and book it")

    pending = gate.get_pending(CHAT)
    assert pending is not None and f"yes:{pending.action_id}" in reply
    assert pending.payload["start"] == (midnight + timedelta(minutes=expected_start)).isoformat()
    assert pending.payload["end"] == (midnight + timedelta(minutes=expected_start + 60)).isoformat()
    assert not writes.events


def test_explicit_midnight_does_not_propose_a_different_time(lane):
    settings, gate, writes = lane
    document_memory_store(settings.data_dir).set_preference("working hours", "00:00-08:00")
    reply = _chat(lane, "Find an hour tomorrow at midnight and book it")
    assert "What other time should I check?" in reply
    assert gate.get_pending(CHAT) is None and not writes.events


@pytest.mark.parametrize("scenario", ["flag unset", "read only", "calendar denied", "fully busy", "write disabled"])
def test_only_eligible_booking_creates_a_proposal(lane, monkeypatch, scenario):
    _, gate, writes = lane
    prompt = PROMPT
    if scenario == "flag unset":
        monkeypatch.delenv(BOOKING_FLAG)
    elif scenario == "read only":
        prompt = LOOKUP
    elif scenario == "calendar denied":
        set_calendar_backend_for_tests(FakeCalendarBackend(permission="denied"))
    elif scenario == "fully busy":
        prompt = "Find an hour for lunch with Sam Monday next week and book it"
        set_calendar_backend_for_tests(FakeCalendarBackend([CalendarEvent("Synthetic busy", _at(11), _at(14))]))
    elif scenario == "write disabled":
        monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "0")
    reply = _chat(lane, prompt)
    assert "yes:" not in reply
    assert gate.get_pending(CHAT) is None and not writes.events
