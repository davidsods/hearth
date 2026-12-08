"""HEA-249: explicit calendar dates, ranges, clock times, and unresolved phrases."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from hearth_nb.calendar_read import (
    CALENDAR_DAY_UNRESOLVED_MSG,
    parse_calendar_query,
)
from hearth_nb.tools.calendar_read import ListCalendarEventsTool


TZ = "America/Los_Angeles"
REF_DEC = datetime(2026, 12, 8, 10, 0, tzinfo=ZoneInfo(TZ))


@pytest.mark.parametrize(
    "text,exp_label,exp_start,exp_end",
    [
        ("what's on Dec 12", "December 12", (2026, 12, 12), (2026, 12, 12)),
        ("What's on December 12th?", "December 12", (2026, 12, 12), (2026, 12, 12)),
        ("what's on 12/12", "December 12", (2026, 12, 12), (2026, 12, 12)),
        ("what's on the 15th", "December 15", (2026, 12, 15), (2026, 12, 15)),
        ("What's on next week?", "next week", (2026, 12, 14), (2026, 12, 20)),
        ("What's on next month?", "next month", (2027, 1, 1), (2027, 1, 31)),
    ],
)
def test_explicit_dates_and_ranges(
    text: str,
    exp_label: str,
    exp_start: tuple[int, int, int],
    exp_end: tuple[int, int, int],
) -> None:
    q = parse_calendar_query(text, tz_name=TZ, reference_utc=REF_DEC)
    assert q.resolved is True
    assert q.label == exp_label
    assert q.start_local.date().timetuple()[:3] == exp_start
    assert q.end_local.date().timetuple()[:3] == exp_end


@pytest.mark.parametrize(
    "text,exp_start,exp_end,exp_label_parts",
    [
        (
            "what's on at noon",
            (12, 0),
            (13, 0),
            ("today", "at noon"),
        ),
        (
            "anything at 3pm today",
            (15, 0),
            (16, 0),
            ("today", "at 3pm"),
        ),
        (
            "any meetings at 10:30 am?",
            (10, 30),
            (11, 30),
            ("today", "at 10:30am"),
        ),
    ],
)
def test_clock_times_default_to_today(
    text: str,
    exp_start: tuple[int, int],
    exp_end: tuple[int, int],
    exp_label_parts: tuple[str, ...],
) -> None:
    q = parse_calendar_query(text, tz_name=TZ, reference_utc=REF_DEC)
    assert q.resolved is True
    assert (q.start_local.hour, q.start_local.minute) == exp_start
    assert (q.end_local.hour, q.end_local.minute) == exp_end
    for part in exp_label_parts:
        assert part in q.label


def test_clock_time_late_evening_one_hour_window() -> None:
    q = parse_calendar_query("anything at 11pm", tz_name=TZ, reference_utc=REF_DEC)
    assert (q.start_local.hour, q.start_local.minute) == (23, 0)
    assert q.end_local.date() == q.start_local.date() + timedelta(days=1)
    assert (q.end_local.hour, q.end_local.minute) == (0, 0)

    q2 = parse_calendar_query("meetings at 11:30pm today", tz_name=TZ, reference_utc=REF_DEC)
    assert (q2.start_local.hour, q2.start_local.minute) == (23, 30)
    assert q2.end_local.date() == q2.start_local.date() + timedelta(days=1)
    assert (q2.end_local.hour, q2.end_local.minute) == (0, 30)


def test_clock_time_dst_spring_forward() -> None:
    """March 14, 2027 2:30am America/Los_Angeles is inside the DST gap; must not crash."""
    ref = datetime(2027, 3, 14, 10, 0, tzinfo=ZoneInfo(TZ))
    q = parse_calendar_query("anything at 2:30am today", tz_name=TZ, reference_utc=ref)
    assert q.resolved is True
    assert q.start_local.tzinfo == ZoneInfo(TZ)
    assert q.end_local - q.start_local == timedelta(hours=1)


def test_slash_date_us_month_day_and_explicit_past_year() -> None:
    """Slash dates are US M/D; an explicit year is honored even when before *ref*."""
    q = parse_calendar_query("what's on 3/15", tz_name=TZ, reference_utc=REF_DEC)
    assert q.start_local.date() == datetime(2027, 3, 15).date()

    ref = datetime(2026, 6, 1, 9, 0, tzinfo=ZoneInfo(TZ))
    q_past = parse_calendar_query("what's on 1/10/2025", tz_name=TZ, reference_utc=ref)
    assert q_past.start_local.date() == datetime(2025, 1, 10).date()


def test_this_week_range_through_sunday() -> None:
    """Tuesday ref → today through Sunday in the user's timezone."""
    q = parse_calendar_query("what's on this week", tz_name=TZ, reference_utc=REF_DEC)
    assert q.resolved is True
    assert q.label == "this week"
    assert q.start_local.date() == REF_DEC.date()
    assert q.end_local.date() == datetime(2026, 12, 13).date()


def test_month_boundary_ordinal() -> None:
    ref = datetime(2026, 1, 30, 9, 0, tzinfo=ZoneInfo("UTC"))
    q = parse_calendar_query("what's on the 15th", tz_name="UTC", reference_utc=ref)
    assert q.label == "February 15"
    assert q.start_local.date() == datetime(2026, 2, 15).date()


def test_year_rollover_named_month() -> None:
    ref = datetime(2026, 12, 31, 23, 0, tzinfo=ZoneInfo("UTC"))
    q = parse_calendar_query("What's on Jan. 5?", tz_name="UTC", reference_utc=ref)
    assert q.label == "January 5"
    assert q.start_local.date() == datetime(2027, 1, 5).date()


def test_unresolved_whats_on_without_date() -> None:
    q = parse_calendar_query("what's on my calendar", tz_name=TZ, reference_utc=REF_DEC)
    assert q.resolved is False


def test_tool_returns_unresolved_message(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from hearth_nb.reminders.runtime import ReminderTurnContext, set_reminder_turn_context

    monkeypatch.setenv("HEARTH_NB_CALENDAR_READ_ENABLED", "true")
    set_reminder_turn_context(ReminderTurnContext(chat_id="1", user_turn_text="what's on my calendar"))

    async def _run() -> str:
        return str(await ListCalendarEventsTool().execute())

    assert asyncio.run(_run()) == CALENDAR_DAY_UNRESOLVED_MSG
