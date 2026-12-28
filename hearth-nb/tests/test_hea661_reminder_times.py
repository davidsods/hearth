"""HEA-661: a reminder is set for the time that was said, or Hearth asks."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from hearth_nb.reminders import runtime
from hearth_nb.reminders.when import (
    ASK_TIME,
    ASK_WHEN,
    PASSED,
    SKIPPED,
    due_for_request,
    due_from_text,
    mentions_new_time,
    parse_when,
    split_request,
)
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
    ("at half past four", "2026-12-28T16:30"),
    ("at half past 9", "2026-12-28T21:30"),
    ("at quarter past 3 pm", "2026-12-28T15:15"),
    ("tomorrow at quarter to one", "2026-12-29T12:45"),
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
    ("at half past 13", ASK_WHEN),
    ("at quarter to 12 pm", ASK_WHEN),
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
    ("move the 3 pm reminder to 5 pm", "2026-12-28T17:00"),
    ("Set a 3 pm reminder to call Sam", "2026-12-28T15:00"),
    ("rename my 3 pm reminder to checkup", None),
    ("Tomorrow: set a reminder to call Sam at 3 pm", None),
    ("Set a reminder at 3 pm for Friday's party", None),
    ("Set a reminder for 5 pm: call Sam", "2026-12-28T17:00"),
    ("move my 3 pm reminder an hour later", None),
    ("Set a reminder an hour before my 3 pm meeting", None),
    ("Set a reminder for 9 pm UTC to call Sam", None),
    ("Set a reminder for 9 am London time to call Sam", None),
    ("Set a reminder every month at 9 am to pay rent", None),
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


@pytest.mark.parametrize(("text", "due_iso", "repeats", "due"), [
    # Live qwen4 calls: the model has no clock and made these dates up.
    ("Add a reminder for noon tomorrow: call the plumber", "2025-10-27T12:00:00", False, "2026-12-29T12:00"),
    ("Please set a reminder for Wednesday at 16:45 to pick up the parcel", "2026-04-08T16:45:00", False, "2026-12-30T16:45"),
    ("Set a reminder every Monday at 5 pm to submit my timesheet", "2023-10-23T17:00:00", True, "2026-12-28T17:00"),
    # A wrong date in the future loses to the user's words as well.
    ("Set a reminder for tomorrow at 3 pm to call Sam", "2027-05-01T15:00:00", False, "2026-12-29T15:00"),
    # The words name no single local time, so a time that can be right is used.
    ("Set a reminder on January 12, 2035 at 8:30 am UTC", "2035-01-12T08:30:00Z", False, "2035-01-12T03:30"),
    ("Set a reminder an hour before my 3 pm meeting", "2026-12-28T14:00:00", False, "2026-12-28T14:00"),
    ("Set a reminder every month on the 1st at 9 am", "2023-11-01T09:00:00", True, "2023-11-01T09:00"),
    # Nothing usable: ask.
    ("Set a reminder an hour before my 3 pm meeting", "2025-01-16T14:00:00", False, ASK_WHEN),
    ("Set a reminder for Friday to pay the rent", "2025-01-17T09:00:00", False, ASK_TIME),
    ("Set a reminder for 9 am today to post the letter", "2027-01-16T09:00:00", False, PASSED),
    ("Set a reminder to buy stamps", "soon", False, ASK_WHEN),
    ("Set a reminder to buy stamps", None, False, ASK_WHEN),
])
def test_words_come_before_the_time_from_the_model(text, due_iso, repeats, due):
    assert due_for_request(text, due_iso, NOW, repeats=repeats) == (due if due.endswith("?") else _at(due))


@pytest.mark.parametrize(("text", "expected"), [
    ("Change the mom reminder to call mom and dad", False),
    ("rename my 3 pm reminder to checkup", False),
    ("yes", False),
    ("move my dentist reminder to Friday", True),
    ("push the 3 pm reminder an hour later", True),
    ("change the 3 pm reminder to 5", True),
])
def test_mentions_new_time(text, expected):
    assert mentions_new_time(text) is expected


@pytest.mark.parametrize(("text", "kwargs", "reply", "due"), [
    ("rename my 3 pm reminder to checkup", {"new_title": "checkup", "due_iso": "2025-01-16T15:00:00"}, "checkup", "2099-07-01T09:00"),
    ("move the 9 am reminder to January 12, 2098 at 5 pm", {"due_iso": "2025-01-16T17:00:00"}, "5:00 PM", "2098-01-12T17:00"),
    ("move my dentist reminder to Friday", {"due_iso": "2025-01-17T09:00:00"}, ASK_TIME, "2099-07-01T09:00"),
])
def test_update_changes_only_what_was_asked(tmp_path, monkeypatch, text, kwargs, reply, due):
    from hearth_nb.tools import reminders as tools

    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(tools, "default_user_timezone", lambda: "America/New_York")
    runtime.reset_reminder_service_for_tests()

    async def run():
        def turn(said, sid):
            runtime.set_reminder_turn_context(runtime.ReminderTurnContext(chat_id="7", user_turn_text=said, source_message_id=sid))

        turn("Set a reminder", "a")
        await tools._add("dentist", due_iso="2099-07-01T09:00:00")
        turn(text, "b")
        answer = await tools._update(text_match="dentist", **kwargs)
        return answer, tools._svc().store.list_for_chat("7")

    try:
        answer, rows = asyncio.run(run())
    finally:
        runtime.reset_reminder_service_for_tests()
    assert reply in answer
    assert [datetime.fromisoformat(row.due_at_utc).astimezone(NY) for row in rows] == [_at(due)]
