"""HEA-473 synthetic calendar create/move undo (fake EventKit backend)."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from hearth_nb import calendar_write as cw
from hearth_nb.action_journal import record_list_add, reset_journal_store_for_tests
from hearth_nb.calendar_event_registry import (
    get_stored_calendar_event,
    reset_calendar_event_registry_for_tests,
)
from hearth_nb.lists.runtime import get_lists_store
from hearth_nb.undo_turn import try_undo_turn_reply

CHAT = "473"
TZ = ZoneInfo("UTC")


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "hearth.db"))
    for key in ("UNDO", "CALENDAR_WRITE", "LISTS"):
        monkeypatch.setenv(f"HEARTH_NB_{key}_ENABLED", "1")
    reset_journal_store_for_tests()
    fake = cw.FakeCalendarWriteBackend()
    cw.set_calendar_write_backend_for_tests(fake)
    yield fake
    cw.reset_calendar_write_backend_for_tests()
    reset_calendar_event_registry_for_tests()
    reset_journal_store_for_tests()


def request(hour=10, **fields):
    values = dict(title="Synthetic dentist", calendar="Work", location=None, notes=None)
    values.update(fields)
    return cw.CalendarWriteRequest(
        start=datetime(2027, 1, 8, hour, tzinfo=TZ),
        end=datetime(2027, 1, 8, hour + 1, tzinfo=TZ),
        **values,
    )


def create(backend, **fields):
    cw.execute_create_event(request(**fields), chat_id=CHAT)
    return next(reversed(backend.events))


def move(eid, **fields):
    values = dict(title=None, calendar=None)
    values.update(fields)
    cw.execute_update_event(eid, request(hour=15, **values), chat_id=CHAT)


def undo(n):
    return try_undo_turn_reply("undo that", chat_id=CHAT, source_message_id=str(n))


def test_undo_create_removes_only_that_event(backend):
    keep = backend.create_event(request(title="Untouched")).event_id
    eid = create(backend)
    reply = undo(1)
    assert reply.startswith("Undid: removed the calendar event 'Synthetic dentist' on Friday, January 8")
    assert list(backend.events) == [keep]
    assert get_stored_calendar_event(eid) is None


def test_undo_move_restores_time_and_clears_added_location(backend):
    eid = create(backend, notes="Bring card")
    move(eid, location="Synthetic Street")
    reply = undo(1)
    assert reply.startswith("Undid: moved 'Synthetic dentist' back to ")
    event = backend.events[eid]
    assert (event.start_local, event.location or "", event.notes) == (request().start, "", "Bring card")
    assert get_stored_calendar_event(eid).start == request().start


def test_later_edit_is_left_alone(backend):
    eid = create(backend)
    move(eid)
    backend.update_event(eid, request(hour=18))
    assert "left it alone" in undo(1)
    assert backend.events[eid].start_local == request(hour=18).start


def test_renamed_calendar_still_undoes(backend):
    eid = create(backend)
    move(eid)
    backend.rename_calendar("Work", "Job")
    assert undo(1).startswith("Undid: moved")
    assert backend.events[eid].start_local == request().start
    assert backend.event_calendars[eid] == "Job"


def test_calendar_change_is_reversed_and_create_can_then_be_undone(backend):
    eid = create(backend)
    move(eid, calendar="Home")
    assert undo(1).startswith("Undid: moved")
    assert list(backend.event_calendars.values()) == ["Work"]
    assert undo(2).startswith("Undid: removed")
    assert not backend.events


def test_missing_event_is_reported_and_nothing_else_changes(backend):
    other = backend.create_event(request(title="Other")).event_id
    eid = create(backend)
    backend.delete_event(eid)
    assert "can't find that event" in undo(1)
    assert list(backend.events) == [other]


def test_unreachable_calendar_can_be_retried(backend):
    create(backend)
    backend.permission = "denied"
    assert "couldn't reach Calendar" in undo(1)
    backend.permission = "granted"
    assert undo(2).startswith("Undid: removed")


def test_retried_message_never_undoes_twice_and_mixed_types_walk_back(backend):
    get_lists_store().add_items(chat_id=CHAT, list_name="shopping", items=["oat milk"])
    record_list_add(chat_id=CHAT, list_name="shopping", items=["oat milk"])
    create(backend)
    first = undo(7)
    assert undo(7) == first
    assert not backend.events
    assert "shopping" in undo(8)


def test_no_snapshot_means_no_guessing(backend, monkeypatch):
    monkeypatch.setattr(backend, "get_event", lambda _eid: (_ for _ in ()).throw(OSError()))
    create(backend)
    assert "couldn't record its details" in undo(1)
    assert len(backend.events) == 1
