"""HEA-661: a reminder is set for the time that was said, or Hearth asks."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from hearth_nb.reminders import runtime
from hearth_nb.reminders.when import ASK_TIME, ASK_WHEN, PASSED, SKIPPED, due_from_text, parse_when, split_request
from hearth_nb.turn.handlers.reminder_early import parse_create_reminder

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 28, 10, 0, tzinfo=NY)  # a Monday


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=NY)


@pytest.mark.parametrize(("phrase", "due"), [
    ("at 3 pm", "2026-12-28T15:00"),
    ("at 3pm", "2026-12-28T15:00"),
    ("at 3 p.m.", "2026-12-28T15:00"),
    ("at 8:30 a.m.", "2026-12-29T08:30"),
    ("at 12 am", "2026-12-29T00:00"),
    ("at 12 pm", "2026-12-28T12:00"),
    ("at noon", "2026-12-28T12:00"),
    ("at midnight", "2026-12-29T00:00"),
    ("at 15:45", "2026-12-28T15:45"),
    ("at 09:00", "2026-12-29T09:00"),
    # A bare hour is the next time that a clock shows it.
    ("at 11", "2026-12-28T11:00"),
    ("at 5", "2026-12-28T17:00"),
    ("at 9", "2026-12-28T21:00"),
    ("at 9:30", "2026-12-28T21:30"),
    ("at 12", "2026-12-28T12:00"),
    ("at 3 o'clock", "2026-12-28T15:00"),
    # With a day, 7 to 12 is the morning or noon and 1 to 6 the afternoon.
    ("tomorrow at 9", "2026-12-29T09:00"),
    ("at 9 tomorrow", "2026-12-29T09:00"),
    ("tomorrow at 3", "2026-12-29T15:00"),
    ("tomorrow at 9:30 pm", "2026-12-29T21:30"),
    ("today at 5", "2026-12-28T17:00"),
    ("tonight at 8", "2026-12-28T20:00"),
    ("at 8 tonight", "2026-12-28T20:00"),
    ("at 9 in the morning", "2026-12-29T09:00"),
    ("at 9 this evening", "2026-12-28T21:00"),
    ("tomorrow morning at 6", "2026-12-29T06:00"),
    ("tomorrow evening at 8", "2026-12-29T20:00"),
    ("on Friday at 9", "2027-01-01T09:00"),
    ("Friday at 3:15 pm", "2027-01-01T15:15"),
    ("Monday at 5 pm", "2026-12-28T17:00"),
    ("Monday at 9 am", "2027-01-04T09:00"),
    ("next Monday at 5 pm", "2027-01-04T17:00"),
    ("the day after tomorrow at noon", "2026-12-30T12:00"),
    ("on January 12 at 8:30 am", "2027-01-12T08:30"),
    ("on January 12th, 2035 at 8:30 am", "2035-01-12T08:30"),
    ("on the 12th of January at 9 am", "2027-01-12T09:00"),
    ("2027-02-03 at 14:00", "2027-02-03T14:00"),
    ("on 1/31 at 9 am", "2027-01-31T09:00"),
    ("in 20 minutes", "2026-12-28T10:20"),
    ("in an hour", "2026-12-28T11:00"),
    ("in half an hour", "2026-12-28T10:30"),
    ("in two hours", "2026-12-28T12:00"),
    ("in 3 days", "2026-12-31T10:00"),
    ("in 3 days at 9 am", "2026-12-31T09:00"),
    ("in a week at 9 am", "2027-01-04T09:00"),
])
def test_time_that_was_said(phrase, due):
    assert parse_when(phrase, NOW) == _at(due)
    if not re.match(r"\d{4}-", phrase):
        assert due_from_text(f"Remind me {phrase} to check the compass", NOW) == _at(due)
    assert due_from_text(f"Remind me to check the compass {phrase}.", NOW) == _at(due)


@pytest.mark.parametrize(("phrase", "question"), [
    ("at 25", ASK_WHEN),
    ("at 9:75", ASK_WHEN),
    ("at 13 pm", ASK_WHEN),
    ("at 0 am", ASK_WHEN),
    ("tomorrow", ASK_TIME),
    ("on Friday", ASK_TIME),
    ("in the morning", ASK_TIME),
    ("tomorrow at 25", ASK_TIME),
    ("today at 9 am", PASSED),
    ("2026-12-01 at 9 am", PASSED),
    ("at 9 am in the evening", ASK_WHEN),
    ("at 15:00 in the morning", ASK_WHEN),
    ("tonight at 12", ASK_TIME),
    ("Friday at midnight", ASK_TIME),
    ("at 9 at 10", ASK_WHEN),
    ("in 0 minutes", ASK_WHEN),
    ("at half past nine", ASK_WHEN),
    ("at 9 pm UTC", ASK_WHEN),
    ("on February 30 at 9 am", None),
    ("on 3/4 at 9 am", None),
])
def test_unclear_time_gets_a_question(phrase, question):
    asked = parse_when(phrase, NOW)
    assert isinstance(asked, str) and asked.endswith("?")
    # "Tonight at 12" names no date word, so the wider question is fine too.
    assert question in (None, asked) or phrase == "tonight at 12" and asked == ASK_WHEN


def test_clock_changes():
    before_spring = datetime(2027, 3, 13, 12, 0, tzinfo=NY)
    assert parse_when("tomorrow at 2:30 am", before_spring) == SKIPPED
    due = parse_when("tomorrow at 9 am", before_spring)
    assert (due.hour, due.astimezone(timezone.utc).hour) == (9, 13)
    # Elapsed time stays exact across the change, and days keep the clock time.
    night = datetime(2027, 3, 14, 1, 30, tzinfo=NY)
    assert parse_when("in 2 hours", night).astimezone(timezone.utc) - night.astimezone(timezone.utc) == timedelta(hours=2)
    assert parse_when("in 1 day", before_spring).hour == 12


@pytest.mark.parametrize("hour", range(24))
def test_every_clock_time_is_right_from_every_hour(hour):
    now = NOW.replace(hour=hour, minute=17)
    for said in range(1, 13):
        for half in ("am", "pm"):
            for minute in (0, 5, 17, 30):
                due = parse_when(f"at {said}:{minute:02d} {half}", now)
                assert (due.strftime("%I:%M %p").lower(), due > now) == (f"{said:02d}:{minute:02d} {half}", True)
                assert due - now <= timedelta(days=1)
        bare = parse_when(f"at {said}", now)
        assert bare.hour % 12 == said % 12 and timedelta(0) < bare - now <= timedelta(hours=12)


@pytest.mark.parametrize(("text", "task"), [
    ("Remind me to check the box on the shelf at 9", "check the box on the shelf"),
    ("Remind me to look at 5 maps on Friday at 3 pm", "look at 5 maps"),
    ("Remind me on Friday at 9 to meet Sam in the park", "meet Sam in the park"),
    ("Remind me at 5 about the dentist please", "dentist"),
    ("Remind me in 20 minutes to turn off the oven, thanks", "turn off the oven"),
    ("Remind me to call mom by 6 pm!", "call mom"),
    ("Please remind me tomorrow to water the fern", "water the fern"),
])
def test_task_is_kept_whole(text, task):
    assert parse_create_reminder(text) == task


@pytest.mark.parametrize("text", [
    "Remind me to check the compass at 9 and tell Sam",
    "Remind me at 9 to check the compass tomorrow",
    "Remind me to stretch at 9 every day",
    "Remind me to stretch every Monday at 9",
    "Remind me on Mondays at 9 to stretch",
    "Remind me at 9 pm UTC to check the compass",
    "Remind me when it is 9 to check the compass",
])
def test_anything_left_over_goes_to_the_model(text):
    assert split_request(text) is None and parse_create_reminder(text) is None


@pytest.mark.parametrize(("text", "due"), [
    ("Set a reminder for the dentist tomorrow at 3 pm", "2026-12-29T15:00"),
    ("move my dentist reminder to 5pm", "2026-12-28T17:00"),
    ("Set a reminder every day at 9 to stretch", "2026-12-29T09:00"),
    ("Remind me every Friday at 4 to send the report", "2027-01-01T16:00"),
    ("move the 3 pm reminder to 5 pm", None),
    ("set a reminder to look at 5 maps", None),
    ("set a reminder about version 10:30-beta", None),
    ("", None),
])
def test_tool_without_a_time_from_the_model(text, due):
    result = due_from_text(text, NOW)
    assert result == (_at(due) if due else ASK_WHEN)


def test_reply_and_saved_time_agree():
    due = runtime.resolve_due_time(
        user_text="Remind me on Friday at 3 pm to call Sam", due_iso=None, tz_name="America/New_York",
        reference_utc=NOW.astimezone(timezone.utc),
    )
    assert due.due_at_utc == datetime(2027, 1, 1, 20, 0, tzinfo=timezone.utc)
    assert due.display_local == "Fri, Jan 1, 2027 at 3:00 PM EST"
    asked = runtime.resolve_due_time(user_text="Remind me at 25 to call", due_iso=None, tz_name="America/New_York")
    assert asked == f"CLARIFY: {ASK_WHEN}"
