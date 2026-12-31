"""Synthetic intervals through the read-only availability chat path."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from hearth_nb import calendar_read
from hearth_nb.app import chat, load_settings
from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.calendar_availability import availability_request, availability_windows, find_free_slots, working_hours
from hearth_nb.calendar_read import CalendarEvent, CalendarListResult, FakeCalendarBackend, set_calendar_backend_for_tests
from hearth_nb.calendar_write import FakeCalendarWriteBackend, set_calendar_write_backend_for_tests
from hearth_nb.document_memory import document_memory_store
from hearth_nb.google import api, oauth_flow
from hearth_nb.turn.handlers import calendar_early

TZ = ZoneInfo("America/New_York")
REFERENCE = datetime(2026, 6, 1, 8, tzinfo=TZ)  # Monday
CHAT, USER = "434", "435"


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return REFERENCE.astimezone(tz)


def _at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 6, day, hour, minute, tzinfo=TZ)


def _event(start: datetime, end: datetime, *, busy: bool = True) -> CalendarEvent:
    return CalendarEvent("Fixture-only busy label", start, end, busy=busy)


@pytest.fixture
def calendar(monkeypatch, tmp_path):
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv("HEARTH_NB_CALENDAR_FREE_TIME_ENABLED", "1")
    monkeypatch.delenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", raising=False)
    monkeypatch.setenv("HEARTH_NB_GOOGLE_CONNECT_ENABLED", "0")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_USER_TIMEZONE", TZ.key)
    monkeypatch.setenv("HEARTH_NB_PERSISTED_APPROVALS_ENABLED", "0")
    monkeypatch.setattr(calendar_early, "datetime", _Clock)
    monkeypatch.setattr(calendar_early, "default_user_timezone", lambda: TZ.key)
    local = FakeCalendarBackend()
    set_calendar_backend_for_tests(local)
    settings = load_settings()
    try:
        yield settings
    finally:
        set_calendar_backend_for_tests(None)


def _chat(calendar, prompt: str, *, gate=None) -> str:
    return asyncio.run(chat(prompt, settings=calendar, chat_id=CHAT, user_id=USER, approval_gate=gate))


@pytest.mark.parametrize(
    ("prompt", "minutes", "start", "end"),
    [
        ("When am I free Thursday afternoon?", None, (4, 12), (4, 17)),
        ("Find 30 min Thursday morning", 30, (4, 9), (4, 12)),
        ("Find a free slot for an hour and 30 minutes Thursday afternoon", 90, (4, 12), (4, 17)),
        ("Find 1 hour, half a minute Thursday afternoon", 61, (4, 12), (4, 17)),
        ("Find 1.1 hours Thursday afternoon", 66, (4, 12), (4, 17)),
        ("Find 45 minutes for morning planning Thursday afternoon", 45, (4, 12), (4, 17)),
        ("Find 45 minutes for morning planning in the afternoon on Thursday", 45, (4, 12), (4, 17)),
        ("Find an hour for lunch with Sam next week", 60, (8, 11), (14, 14)),
        ("Could you find 90 minutes next Thursday evening?", 90, (4, 17), (4, 20)),
        ("Find time for planning tomorrow afternoon", None, (2, 12), (2, 17)),
        ("When am I free the day after tomorrow?", None, (3, 9), (3, 17)),
        ("Find time for planning the day after tomorrow afternoon", None, (3, 12), (3, 17)),
        ("Find a free slot for half an hour tomorrow", 30, (2, 9), (2, 17)),
        ("Find a 30-minute slot Thursday next week", 30, (11, 9), (11, 17)),
        ("When am I available next week Thursday afternoon?", None, (11, 12), (11, 17)),
    ],
)
def test_availability_parses_request(calendar, prompt, minutes, start, end):
    request = availability_request(prompt)
    assert request.minutes == minutes
    hours = working_hours("09:00–20:00" if "evening" in prompt else "")
    windows = availability_windows(request, hours, REFERENCE)
    assert windows[0][0] == _at(*start)
    assert windows[-1][1] == _at(*end)


def test_flag_defaults_off(monkeypatch):
    monkeypatch.delenv("HEARTH_NB_CALENDAR_FREE_TIME_ENABLED", raising=False)
    assert availability_request("When am I free Thursday afternoon?") is None


def test_busy_union_subtracts_local_and_google_and_omits_titles(calendar, monkeypatch):
    set_calendar_backend_for_tests(FakeCalendarBackend([
        _event(_at(4, 11), _at(4, 13)),
        _event(_at(4, 14), _at(4, 15), busy=False),
        _event(_at(4, 16, 30), _at(4, 18)),
    ]))
    monkeypatch.setenv("HEARTH_NB_GOOGLE_CONNECT_ENABLED", "1")
    monkeypatch.setattr(oauth_flow, "is_google_connected", lambda: True)
    monkeypatch.setattr(api, "access_token_or_reconnect_message", lambda: "synthetic")
    monkeypatch.setattr(api, "_TEST_CALENDAR", api.FakeGoogleCalendarBackend((
        _event(_at(4, 12, 30), _at(4, 14)),
        _event(_at(4, 15, 30), _at(4, 16, 15)),
    )))
    reply = _chat(calendar, "Find 90 minutes Thursday afternoon")
    assert "2:00 PM–3:30 PM" in reply
    assert reply.count("•") == 1
    assert "Fixture-only" not in reply


@pytest.mark.parametrize("duration", [
    "an hour and a half", "one and a half hours", "1 hour, and a half", "1 hour 30 minutes",
    "1 hour, 30 minutes", "one hr, and 30 mins",
])
def test_compound_duration_excludes_shorter_gaps(calendar, duration):
    set_calendar_backend_for_tests(FakeCalendarBackend([
        _event(_at(4, 12), _at(4, 13)),
        _event(_at(4, 14, 15), _at(4, 15)),
        _event(_at(4, 16, 30), _at(4, 17)),
    ]))
    reply = _chat(calendar, f"Find {duration} Thursday afternoon")
    assert "90 minutes" in reply
    assert "3:00 PM–4:30 PM" in reply
    assert "1:00 PM–2:15 PM" not in reply
    assert reply.count("•") == 1


def test_decimal_duration_rounds_up_and_excludes_shorter_gaps(calendar):
    set_calendar_backend_for_tests(FakeCalendarBackend([
        _event(_at(4, 12, 15), _at(4, 13)),
        _event(_at(4, 13, 35) + timedelta(seconds=45), _at(4, 14)),
        _event(_at(4, 14, 36), _at(4, 17)),
    ]))
    reply = _chat(calendar, "Find a free slot for 35.5 minutes Thursday afternoon")
    assert "36 minutes" in reply
    assert "2:00 PM–2:36 PM" in reply
    assert reply.count("•") == 1


@pytest.mark.parametrize(("prompt", "day"), [
    ("Find 30 minutes for planning in the afternoon, if possible", 1),
    ("Find 30 minutes for planning in the afternoon on Thursday", 4),
    ("Find 45 minutes for morning planning Thursday afternoon", 4),
])
def test_part_of_day_after_purpose_excludes_morning(calendar, prompt, day):
    set_calendar_backend_for_tests(FakeCalendarBackend([_event(_at(day, 12), _at(day, 17))]))
    reply = _chat(calendar, prompt)
    assert "no free slots" in reply and "afternoon" in reply
    assert "9:00 AM" not in reply and "•" not in reply


@pytest.mark.parametrize("prompt", [
    "Find 45 minutes on Thursday for morning planning",
    "Find a free slot on Thursday for 45 minutes for morning planning",
])
def test_purpose_after_date_keeps_afternoon_available(calendar, prompt):
    set_calendar_backend_for_tests(FakeCalendarBackend([_event(_at(4, 9), _at(4, 12))]))
    reply = _chat(calendar, prompt)
    assert "45 minutes" in reply
    assert "Thu Jun 4, 12:00 PM–5:00 PM" in reply
    assert reply.count("•") == 1


def test_question_purpose_is_distinct_from_requested_morning(calendar):
    set_calendar_backend_for_tests(FakeCalendarBackend([_event(_at(4, 9), _at(4, 12))]))
    reply = _chat(calendar, "When am I free Thursday for morning planning?")
    assert "Thu Jun 4, 12:00 PM–5:00 PM" in reply
    assert reply.count("•") == 1
    reply = _chat(calendar, "When am I free Thursday morning?")
    assert "no free slots" in reply and "morning" in reply
    assert "•" not in reply


@pytest.mark.parametrize(("prompt", "part", "purpose", "expected"), [
    ("When am I free Thursday for 90 minutes of morning planning?", None, "morning planning",
     "Thu Jun 4, 12:00 PM–1:30 PM"),
    ("When am I free Thursday morning for 90 minutes?", "morning", "", "no free slots"),
    ("When am I free Thursday for 90 minutes of the morning?", "morning", "", "no free slots"),
    ("When am I free for 90 minutes of morning planning Thursday afternoon?", "afternoon",
     "morning planning", "Thu Jun 4, 12:00 PM–1:30 PM"),
])
def test_hea461_duration_purpose_is_distinct_from_timing(calendar, prompt, part, purpose, expected):
    set_calendar_backend_for_tests(FakeCalendarBackend([
        _event(_at(4, 9), _at(4, 12)),
        _event(_at(4, 13, 30), _at(4, 17)),
    ]))
    request = availability_request(prompt)
    assert request.minutes == 90
    assert request.part_of_day == part
    assert request.purpose == purpose
    reply = _chat(calendar, prompt)
    assert expected in reply
    assert reply.count("•") == (0 if part == "morning" else 1)


@pytest.mark.parametrize(("part", "start", "end"), [
    ("afternoon", 12, 17),
    ("evening", 17, 20),
])
def test_hea461_duration_of_the_part_limits_the_window(calendar, part, start, end):
    request = availability_request(f"When am I free Thursday for 90 minutes of the {part}?")
    assert request.minutes == 90
    assert request.purpose == ""
    assert availability_windows(request, working_hours("09:00–20:00"), REFERENCE) == [
        (_at(4, start), _at(4, end)),
    ]


@pytest.mark.parametrize(("suffix", "day"), [("", "Mon Jun 1"), (" on Thursday", "Thu Jun 4")])
def test_hea461_next_weekend_in_purpose_keeps_requested_day(calendar, suffix, day):
    prompt = f"Find 45 minutes for next weekend planning{suffix}"
    request = availability_request(prompt)
    assert request.purpose == "next weekend planning"
    assert request.weekend is None
    reply = _chat(calendar, prompt)
    assert f"{day}, 9:00 AM–5:00 PM" in reply
    assert reply.count("•") == 1


@pytest.mark.parametrize(("when", "part", "days", "start", "end"), [
    ("Thursday", "morning", (4,), 9, 12),
    ("Thursday", "afternoon", (4,), 12, 17),
    ("Thursday", "evening", (4,), 17, 20),
    ("this weekend", "morning", (6, 7), 9, 12),
])
def test_hea461_polite_qualifier_keeps_booked_window(calendar, when, part, days, start, end):
    document_memory_store(calendar.data_dir).set_preference("working hours", "09:00–20:00")
    set_calendar_backend_for_tests(FakeCalendarBackend([
        _event(_at(day, start), _at(day, end)) for day in days
    ]))
    prompt = f"When am I free {when} for 90 minutes of the {part} if you can?"
    request = availability_request(prompt)
    assert request.purpose == ""
    assert request.part_of_day == part
    assert availability_windows(request, working_hours("09:00–20:00"), REFERENCE) == [
        (_at(day, start), _at(day, end)) for day in days
    ]
    reply = _chat(calendar, prompt)
    assert f"no free slots that fit in the {part}" in reply
    assert "•" not in reply


@pytest.mark.parametrize("sunday_busy", [False, True])
def test_hea461_next_weekend_clock_is_read_only(calendar, monkeypatch, sunday_busy):
    monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "1")
    events = [_event(_at(13, 15), _at(13, 16))]
    if sunday_busy:
        events.append(_event(_at(14, 15), _at(14, 16)))
    set_calendar_backend_for_tests(FakeCalendarBackend(events))
    gate = ApprovalGate(PendingApprovalStore(calendar.data_dir / "hearth.db"))
    writes = FakeCalendarWriteBackend()
    set_calendar_write_backend_for_tests(writes)
    try:
        reply = _chat(calendar, "When am I free next weekend at 15:00?", gate=gate)
        if sunday_busy:
            assert "no free slots that fit next weekend at 15:00" in reply
        else:
            assert "Sun Jun 14, 3:00 PM–4:00 PM" in reply
        assert reply.count("•") == (0 if sunday_busy else 1)
        assert gate.get_pending(CHAT) is None and not writes.events
    finally:
        set_calendar_write_backend_for_tests(None)


def test_this_weekend_only_checks_saturday_and_sunday(calendar):
    reply = _chat(calendar, "When am I free this weekend?")
    assert "Sat Jun 6, 9:00 AM–5:00 PM" in reply
    assert "Sun Jun 7, 9:00 AM–5:00 PM" in reply
    assert reply.count("•") == 2


@pytest.mark.parametrize(("prompt", "suffix", "expected"), [
    ("When am I free Thursday morning", " if you have time?", [(_at(4, 9), _at(4, 12))]),
    ("When am I free Thursday for 90 minutes of the morning", " if you have time?",
     [(_at(4, 9), _at(4, 12))]),
    ("When am I free this weekend", ", if you have time?",
     [(_at(6, 9), _at(6, 17)), (_at(7, 9), _at(7, 17))]),
    ("Find a free slot for next weekend", " IF YOU HAVE TIME?",
     [(_at(13, 9), _at(13, 17)), (_at(14, 9), _at(14, 17))]),
    ("Find a free slot for next weekend", " if you have time, please?",
     [(_at(13, 9), _at(13, 17)), (_at(14, 9), _at(14, 17))]),
    ("Find a free slot for next weekend", " if you have time, please…",
     [(_at(13, 9), _at(13, 17)), (_at(14, 9), _at(14, 17))]),
    ("Find a free slot for next weekend", " if you have time, thanks!",
     [(_at(13, 9), _at(13, 17)), (_at(14, 9), _at(14, 17))]),
    ("Find a free slot for next weekend", " if you have time... please, thanks…",
     [(_at(13, 9), _at(13, 17)), (_at(14, 9), _at(14, 17))]),
    ("When am I free Thursday for 90 minutes of the morning", " if you have time, please?",
     [(_at(4, 9), _at(4, 12))]),
    ("When am I free Thursday for 90 minutes of the morning", " if you have time…",
     [(_at(4, 9), _at(4, 12))]),
    ("When am I free next weekend at 15:00", " if you have time, please?",
     [(_at(13, 15), _at(13, 16)), (_at(14, 15), _at(14, 16))]),
])
def test_hea464_polite_suffix_keeps_availability_windows(calendar, prompt, suffix, expected):
    plain = availability_request(f"{prompt}?")
    polite = availability_request(f"{prompt}{suffix}")
    hours = working_hours("")
    assert polite.minutes == plain.minutes
    assert polite.purpose == plain.purpose
    assert polite.clock == plain.clock
    assert availability_windows(plain, hours, REFERENCE) == availability_windows(polite, hours, REFERENCE) == expected


def test_hea464_fully_booked_next_weekend_names_the_weekend(calendar):
    set_calendar_backend_for_tests(FakeCalendarBackend([
        _event(_at(13, 9), _at(13, 17)), _event(_at(14, 9), _at(14, 17)),
    ]))
    assert _chat(calendar, "When am I free next weekend?") == (
        "There are no free slots that fit next weekend within your working hours."
    )


def test_hea464_clock_after_have_time_is_preserved(calendar):
    request = availability_request("When am I free next weekend if you have time at 15:00?")
    assert availability_windows(request, working_hours(""), REFERENCE) == [
        (_at(13, 15), _at(13, 16)), (_at(14, 15), _at(14, 16)),
    ]


@pytest.mark.parametrize(("clock", "busy", "expected_days"), [
    ("3pm", [], ("Sat Jun 6", "Sun Jun 7")),
    ("3pm", [_event(_at(6, 14), _at(6, 15, 30))], ("Sun Jun 7",)),
    ("3pm", [_event(_at(6, 14), _at(6, 15, 30)), _event(_at(7, 15), _at(7, 16))], ()),
    ("15:00", [], ("Sat Jun 6", "Sun Jun 7")),
    ("15:00", [_event(_at(6, 15), _at(6, 16)), _event(_at(7, 15), _at(7, 16))], ()),
    ("7pm", [], ()),
])
def test_clock_qualified_weekend_stays_on_the_weekend(calendar, monkeypatch, clock, busy, expected_days):
    monkeypatch.setenv("HEARTH_NB_CALENDAR_READ_ENABLED", "1")
    monkeypatch.setattr(calendar_read, "datetime", _Clock)
    set_calendar_backend_for_tests(FakeCalendarBackend(busy))
    reply = _chat(calendar, f"When am I free this weekend at {clock}?")
    if expected_days:
        for day in expected_days:
            assert f"{day}, 3:00 PM–4:00 PM" in reply
    else:
        assert "no free slots" in reply and f"this weekend at {clock}" in reply
    assert reply.count("•") == len(expected_days)
    assert "Monday" not in reply and "today" not in reply


def test_clock_qualified_weekend_uses_explicit_duration(calendar):
    reply = _chat(calendar, "Find 30 minutes this weekend for planning at 4:30pm")
    assert "Sat Jun 6, 4:30 PM–5:00 PM" in reply
    assert "Sun Jun 7, 4:30 PM–5:00 PM" in reply
    assert reply.count("•") == 2


@pytest.mark.parametrize("clock", ["4:30pm", "16:30"])
def test_clock_qualified_weekday_uses_explicit_duration(calendar, clock):
    prompt = f"Find 30 minutes Thursday for planning at {clock}"
    reply = _chat(calendar, prompt)
    assert "Thu Jun 4, 4:30 PM–5:00 PM" in reply
    assert reply.count("•") == 1
    set_calendar_backend_for_tests(FakeCalendarBackend([_event(_at(4, 16, 30), _at(4, 17))]))
    reply = _chat(calendar, prompt)
    assert f"no free slots that fit at {clock}" in reply
    assert "weekend" not in reply and "•" not in reply


def test_next_month_searches_through_the_last_day(calendar):
    set_calendar_backend_for_tests(FakeCalendarBackend([
        _event(datetime(2026, 7, 1, 0, tzinfo=TZ), datetime(2026, 7, 31, 0, tzinfo=TZ)),
    ]))
    reply = _chat(calendar, "When am I free next month?")
    assert "Fri Jul 31, 9:00 AM–5:00 PM" in reply
    assert reply.count("•") == 1


@pytest.mark.parametrize(
    ("preference", "window"),
    [
        ("10:30am to 6:15pm", "10:30 AM–6:15 PM"),
        ("09:00 to 10pm", "9:00 AM–10:00 PM"),
        ("9 to 5", "9:00 AM–5:00 PM"),
        (None, "9:00 AM–5:00 PM"),
    ],
)
def test_saved_working_hours(calendar, preference, window):
    if preference is not None:
        document_memory_store(calendar.data_dir).set_preference("working hours", preference)
    assert window in _chat(calendar, "When am I free Thursday?")


def test_early_working_hours_count_as_morning(calendar):
    document_memory_store(calendar.data_dir).set_preference("working hours", "07:00–15:30")
    assert "7:00 AM–12:00 PM" in _chat(calendar, "When am I free Thursday morning?")


@pytest.mark.parametrize("write_flag", ["0", "1"])
def test_named_search_is_read_only(calendar, monkeypatch, write_flag):
    monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", write_flag)
    gate = ApprovalGate(PendingApprovalStore(calendar.data_dir / "hearth.db"))
    writes = FakeCalendarWriteBackend()
    set_calendar_write_backend_for_tests(writes)
    try:
        reply = _chat(calendar, "Find an hour for lunch with Sam next week", gate=gate)
        assert "11:00 AM–2:00 PM" in reply
        assert "yes:" not in reply
        assert gate.get_pending(CHAT) is None and not writes.events
    finally:
        set_calendar_write_backend_for_tests(None)


def test_fully_booked_day(calendar):
    set_calendar_backend_for_tests(FakeCalendarBackend([
        _event(_at(4, 0), _at(5, 0)),
    ]))
    assert "no free slots" in _chat(calendar, "When am I free Thursday?")


def test_unavailable_connected_google_error_is_redacted(calendar, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_GOOGLE_CONNECT_ENABLED", "1")
    monkeypatch.setattr(oauth_flow, "is_google_connected", lambda: True)
    marker = "synthetic-calendar-credential"
    error = f"Your Google connection needs attention. Bearer {marker}"
    monkeypatch.setattr(api, "list_google_calendar_events", lambda **_: error)
    reply = _chat(calendar, "Find an hour for lunch with Sam next week")
    assert "Google connection needs attention" in reply
    assert "Bearer <REDACTED>" in reply and marker not in reply
    assert "•" not in reply


@pytest.mark.parametrize("prompt", ["When am I free Thursday afternoon?", "What's on Thursday afternoon?"])
def test_local_calendar_denial_is_redacted(calendar, monkeypatch, prompt):
    monkeypatch.setenv("HEARTH_NB_CALENDAR_READ_ENABLED", "1")
    marker = "synthetic-local-credential"
    result = CalendarListResult((), "denied", f"Calendar permission denied. Bearer {marker}")
    set_calendar_backend_for_tests(SimpleNamespace(list_events=lambda **_: result))
    reply = _chat(calendar, prompt)
    assert "Calendar permission denied. Bearer <REDACTED>" in reply and marker not in reply


def test_busy_google_read_follows_pages_and_ignores_transparent_events(monkeypatch):
    calls = []
    start = _at(4, 9)
    end = start + timedelta(hours=8)
    times = {"start": {"dateTime": start.isoformat()}, "end": {"dateTime": end.isoformat()}}

    def get_json(url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            return {"items": [{**times, "transparency": "transparent"}], "nextPageToken": "synthetic/token"}
        return {"items": [{**times, "summary": "Fixture-only event"}]}

    monkeypatch.setattr(api, "_HTTP", SimpleNamespace(get_json=get_json))
    monkeypatch.setattr(api, "_auth_header", lambda: {})
    monkeypatch.setattr(api, "access_token_or_reconnect_message", lambda: "synthetic")
    events = api.list_google_calendar_events(start=start, end=end, busy_only=True)
    assert len(events) == 1
    assert calls[1].endswith("pageToken=synthetic%2Ftoken")
    assert find_free_slots([(start, end)], events, 30) == []
