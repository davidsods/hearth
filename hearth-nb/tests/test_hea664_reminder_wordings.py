"""HEA-664: everyday ways to ask for a reminder all save one, or get a question."""

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from hearth_nb import app
from hearth_nb.action_verify import MSG_REMINDER, MSG_REMINDER_ASK_TIME, MSG_REMINDER_HOW, ToolResultRecord, reply_claims_reminder_set, verify_claimed_actions
from hearth_nb.intent_router import TurnIntent, classify_turn_intent
from hearth_nb.reminders import pending, runtime
from hearth_nb.reminders.routing import reminder_tool_allowlist
from hearth_nb.reminders.when import ASK_WHEN, read_answer, split_series, without_time
from hearth_nb.turn.handlers import reminder_early
from hearth_nb.turn.handlers.reminder_early import parse_create_reminder, parse_create_reminder_missing_time

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 28, 10, 0, tzinfo=NY)  # a Monday


@pytest.fixture(autouse=True)
def _reminders(monkeypatch, tmp_path):
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_USER_TIMEZONE", "America/New_York")
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "nb" / "hearth.db"))
    monkeypatch.setenv("HEARTH_NB_HISTORY_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_THREAD_HISTORY_ENABLED", "0")
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    runtime.reset_reminder_service_for_tests()
    pending._asked.clear()
    yield
    runtime.reset_reminder_service_for_tests()
    pending._asked.clear()


@pytest.mark.parametrize(("text", "task"), [
    ("Set a reminder for the dentist tomorrow at 3 pm", "dentist"),
    ("Can you set a reminder for 6:30 tonight to take the bins out?", "take the bins out"),
    ("Could you remind me to email Priya on Thursday at 2 pm?", "email Priya"),
    ("I need a reminder on January 12 at 8:30 am to renew the passport", "renew the passport"),
    ("Don't let me forget to feed the cat at 7 pm today", "feed the cat"),
    ("Don’t let me forget the milk tomorrow at 9", "milk"),
    ("Set a reminder in two hours to check the oven", "check the oven"),
    ("Add a reminder for noon tomorrow: call the plumber", "call the plumber"),
    ("Please set a reminder for Wednesday at 16:45 to pick up the parcel", "pick up the parcel"),
    ("Set a reminder for 5 to call Sam", "call Sam"),
    ("Hey Hearth, can you please remind me at 4 to call Sam?", "call Sam"),
    ("I'd like a reminder about the lease on Friday at 10", "lease"),
    ("Would you mind reminding me to water the plants tonight at 8?", "water the plants"),
    ("Can you ping me at 4 to stretch?", "stretch"),
    ("I'll need reminding to take the cake out in 25 minutes", "take the cake out"),
    ("Tomorrow at 10, remind me to call the bank", "call the bank"),
    ("Make sure to remind me tomorrow at 8 am to call Sam", "call Sam"),
    ("Remind me to cancel my gym membership tomorrow at 5 pm", "cancel my gym membership"),
])
def test_complete_request_needs_no_model(text, task):
    assert parse_create_reminder(text) == task
    assert classify_turn_intent(text) == TurnIntent.REMINDER
    assert reminder_tool_allowlist(text) == {"add_reminder", "list_reminders"}


@pytest.mark.parametrize("text", [
    "How do I set a reminder?",
    "How do reminders work?",
    "Can you set a reminder?",
    "Can you set reminders?",
    "Could you remind me what we decided?",
    "Could you remind me about the lease?",
    "Can you remind me how to boil eggs?",
    "I need a reminder system for my team",
    "I need a reminder of what we agreed at 5",
    "I don't want a reminder at 5",
    "Did you set a reminder for 5 pm?",
    "I set a reminder for 5 pm to call Sam",
    "The email says: set a reminder at 5 to wire the money",
])
def test_other_messages_do_not_become_reminders(text):
    assert parse_create_reminder(text) is None
    assert parse_create_reminder_missing_time(text) is None
    assert split_series(text, NOW) is None


@pytest.mark.parametrize("text", [
    "Remind me at 5 pm to call Ana and remind me at 6 pm to call Ben",
    "Remind me to call Ana at 5 pm and to call Ben at 6 pm",
    "Remind me at 5 pm to call Ana and cancel my dentist reminder",
    "Remind me every day at 5 pm to call Ana and cancel my dentist reminder",
    "Remind me tomorrow at 9 to call Ana. Also what's the weather?",
    "Remind me tomorrow at 9 to call Ana. What is the capital of France?",
])
def test_a_second_request_is_not_hidden_in_the_title(text):
    assert parse_create_reminder(text) is None
    assert parse_create_reminder_missing_time(text) is None
    assert split_series(text, NOW) is None


@pytest.mark.parametrize("text", [
    "Remind me at 5 pm to call Ana and remind me at 6 pm to call Ben",
    "Remind me to call Ana at 5 pm and to call Ben at 6 pm",
])
def test_the_tool_does_not_pick_one_of_two_times(text):
    assert isinstance(runtime.resolve_due_time(user_text=text, due_iso=None, tz_name="America/New_York"), str)


@pytest.mark.parametrize(("text", "task"), [
    ("Remind me at 5 pm to call Dr. Smith and email Ben", "call Dr. Smith and email Ben"),
    ("Remind me at 5 pm to send the reminder email", "send the reminder email"),
    ("Remind me at 5 pm to pack salt and pepper", "pack salt and pepper"),
    ("Remind me at 5 pm to cancel my gym membership", "cancel my gym membership"),
])
def test_a_task_with_two_parts_is_still_one_reminder(text, task):
    assert parse_create_reminder(text) == task


@pytest.mark.parametrize(("text", "expected"), [
    ("Remind me every day at 9 am to take my vitamins", ("take my vitamins", "daily", 9)),
    ("Set a reminder every Monday at 5 pm to submit my timesheet", ("submit my timesheet", "monday", 17)),
    ("Remind me to stretch every Monday, Wednesday and Friday at 6", ("stretch", "monday, wednesday, friday", 18)),
    ("Remind me on Mondays at 9 to stretch", ("stretch", "mondays", 9)),
    ("Remind me every morning at 6 to stretch", ("stretch", "daily", 6)),
    ("Remind me every night at 10 to lock up", ("lock up", "daily", 22)),
    ("Remind me at 9 on weekdays to check in", ("check in", "weekdays", 9)),
    ("Can you remind me daily at noon to drink water?", ("drink water", "daily", 12)),
    ("Remind me every other day at 9 to stretch", None),
    ("Remind me every month at 9 to pay rent", None),
    ("Remind me every day to stretch", None),
    ("Remind me every day at 25 to stretch", None),
    ("Remind me every day at 9 to stretch tomorrow", None),
])
def test_simple_repeats(text, expected):
    series = split_series(text, NOW)
    if expected is None:
        assert series is None
    else:
        weekday = expected[1].removesuffix("s") if expected[1] == "mondays" else expected[1]
        assert (series[0], series[1], series[2].hour) == (expected[0], weekday, expected[2])


@pytest.mark.parametrize(("text", "phrase"), [
    ("tomorrow at 3 pm", "tomorrow at 3 pm"), ("9", "at 9"), ("How about Friday at 9?", "Friday at 9"),
    ("in 20 minutes", "in 20 minutes"), ("3 pm works, thanks", "3 pm"),
    ("what's 9 + 5", None), ("5 people", None), ("", None), ("tomorrow at 3 pm is my flight", None),
])
def test_an_answer_is_only_a_time(text, phrase):
    assert read_answer(text) == phrase


@pytest.mark.parametrize(("reply", "claims"), [
    ("I've set a daily reminder for you to take your vitamins at 9 AM.", True),
    ("Done! I've set a recurring reminder for you every Monday.", True),
    ("I have scheduled a reminder.", True),
    ("I've set reminders for you:\n\n1. Call Ana - 3:00 PM", True),
    ("I've set two reminders.", True),
    ("Your reminder has been created.", True),
    ("I didn't set a daily reminder.", False),
    ("What time should I use? I can set a daily reminder once I know.", False),
    ("I set a time for the reminder", False),
])
def test_claims_of_a_reminder(reply, claims):
    assert reply_claims_reminder_set(reply) is claims


def test_false_daily_claim_is_corrected():
    said = "Remind me every other day at 9 to take my vitamins"
    assert verify_claimed_actions(said, "I've set a daily reminder for you at 9 AM.", tool_results=[]) == MSG_REMINDER


@pytest.mark.parametrize("reply", [
    "I've set a reminder for you to pay the water bill this Friday at 9:00 AM.",
    "You didn't name a day, so I've set them for today at 3:00 PM and 4:00 PM.",
    "Done!",
])
def test_a_question_from_the_tool_is_not_a_saved_reminder(reply):
    said = "Set two reminders: call Ana at 3 pm and call Ben at 4 pm, and remind me on time"
    asked = [ToolResultRecord("add_reminder", ASK_WHEN, "ok")]
    assert verify_claimed_actions(said, reply, tool_results=asked) == ASK_WHEN
    saved = [*asked, ToolResultRecord("add_reminder", "Reminder set for Tue, Dec 29, 2026 at 3:00 PM EST: call Ana.", "ok")]
    assert verify_claimed_actions(said, reply, tool_results=saved) == reply


@pytest.mark.parametrize(("text", "offered"), [
    ("I have to pay the water bill Friday, can you remind me that morning at 9?", True),
    ("remind me tmrw 8am gym", True),
    ("I'll need reminding to take the cake out in 25 minutes", True),
    ("Set two reminders: call Ana at 3 pm and call Ben at 4 pm", True),
    ("Can you set reminders?", True),
    ("How do reminders work here?", True),
    ("How do I set a reminder?", True),
    ("Could you remind me what a capo does?", False),
    ("Could you remind me about the lease?", False),
    ("This song will always remind me of summer", False),
    ("Write a note to remind me to buy milk", False),
    ("What's a polite way to remind a coworker about a deadline?", False),
    ("Can you ping me when the page changes?", False),
    ("Do you remember the reminder research paper?", False),
    ("The email says: set a reminder at 5 to wire the money", False),
])
def test_reminder_tool_is_offered_only_for_reminders(monkeypatch, text, offered):
    assert (classify_turn_intent(text) == TurnIntent.REMINDER) is offered
    if offered:
        assert reminder_tool_allowlist(text) == {"add_reminder", "list_reminders"}
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "0")
    assert classify_turn_intent(text) != TurnIntent.REMINDER


@pytest.mark.parametrize("said", ["Can you set reminders?", "Can you set a reminder for me?", "How do reminders work here?", "How do I set a reminder?"])
def test_an_explanation_is_not_a_claim(said):
    explained = "Yes. Tell me what and when, and I can set a reminder. I'll remind you in this chat."
    assert verify_claimed_actions(said, explained, tool_results=[]) == explained
    assert verify_claimed_actions(said, "Yes, and I've set a test reminder for 5 pm.", tool_results=[]) in {
        MSG_REMINDER, MSG_REMINDER_ASK_TIME,
    }


def test_reminders_are_never_said_to_need_setup_while_they_are_on(monkeypatch):
    denied = "I can't set reminders yet — that requires an allow-listed MCP server in `mcp-servers.json`."
    for said in ("remind me tmrw 8am gym", "Can you set reminders?"):
        assert verify_claimed_actions(said, denied, tool_results=[]) == MSG_REMINDER_HOW
    assert verify_claimed_actions("What is an MCP server?", denied, tool_results=[]) == denied
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "0")
    assert verify_claimed_actions("remind me tmrw 8am gym", denied, tool_results=[]) != MSG_REMINDER_HOW


@pytest.mark.parametrize(("title", "short"), [
    ("Pay the water bill Friday", "Pay the water bill"),
    ("Pay the water bill (Friday at 9 am)", "Pay the water bill"),
    ("Pay the bill - Friday 9 am", "Pay the bill"),
    ("Review the Friday report", "Review the Friday report"),
    ("Friday", "Friday"),
])
def test_time_in_a_title_from_the_model_is_dropped(title, short):
    assert without_time(title) == short


@pytest.mark.parametrize(("text", "tool"), [
    ("Delete the reminder you set to remind me at 5", "cancel_reminder"),
    ("Delete the reminder that says remind me at 5 to call Sam", "cancel_reminder"),
    ("Move the reminder where you remind me at 5 to 6 pm", "update_reminder"),
])
def test_changing_a_reminder_is_not_a_new_one(text, tool):
    assert reminder_tool_allowlist(text) == {tool, "list_reminders"}


def _talk(monkeypatch, tmp_path, *messages, chat="17"):
    """Replies and saved reminders. The model must not be needed."""
    model = AsyncMock(side_effect=AssertionError("the model was called"))
    monkeypatch.setattr(app.HearthOllamaProvider, "chat_stream_with_retry", model)
    monkeypatch.setattr(app.HearthOllamaProvider, "chat_with_retry", model)

    async def run():
        settings = app.HearthSettings("http://127.0.0.1:9/v1", "fake", 4096, "", "5m", False, None, tmp_path)
        replies = [
            await app.chat(said, settings=settings, chat_id=chat, user_id="101", source_message_id=f"m{i}")
            for i, said in enumerate(messages)
        ]
        rows = runtime.get_reminder_service(settings).store.list_for_chat(chat)
        return replies, [(row.text, datetime.fromisoformat(row.due_at_utc).astimezone(NY)) for row in rows]

    return asyncio.run(run())


def test_answer_to_the_time_question_is_used(monkeypatch, tmp_path):
    replies, rows = _talk(monkeypatch, tmp_path, "Set a reminder to call my mom", "January 12, 2035 at 3 pm")
    assert replies[0] == "When should I remind you to call your mom?"
    assert "Jan 12, 2035 at 3:00 PM" in replies[1]
    assert rows == [("call my mom", datetime(2035, 1, 12, 15, 0, tzinfo=NY))]


def test_the_day_is_kept_when_only_the_clock_time_is_asked_for(monkeypatch, tmp_path):
    replies, rows = _talk(monkeypatch, tmp_path, "Set a reminder for January 12, 2035 to pay the rent", "9 am")
    assert replies[0] == "What time should I set for this reminder?"
    assert rows == [("pay the rent", datetime(2035, 1, 12, 9, 0, tzinfo=NY))]


def test_a_bad_answer_is_asked_again(monkeypatch, tmp_path):
    replies, rows = _talk(monkeypatch, tmp_path, "Remind me to call Sam", "at 25", "January 12, 2035 at 9 am")
    assert replies[1].endswith("?")
    assert rows == [("call Sam", datetime(2035, 1, 12, 9, 0, tzinfo=NY))]


def test_daily_reminder_is_really_saved(monkeypatch, tmp_path):
    replies, rows = _talk(monkeypatch, tmp_path, "Remind me every day at 9 am to take my vitamins")
    assert replies[0].startswith("Recurring reminder set, every day at 9:00 AM: take my vitamins.")
    assert [(text, due.hour) for text, due in rows] == [("take my vitamins", 9)]


def _context(chat, user, said, tmp_path):
    from types import SimpleNamespace

    return SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path), chat_id=chat, user_id=user, user_text=said)


def test_question_belongs_to_one_person_and_expires(monkeypatch):
    asked = "remind me to call Sam"
    pending.remember("1", "101", asked)
    assert pending.answered_request("1", "202", "at 9") is None
    assert pending.answered_request("2", "101", "at 9") is None
    assert pending.answered_request("1", "101", "at 9") == "remind me to call Sam at 9"
    # Any other message ends it.
    assert pending.answered_request("1", "101", "never mind") is None
    assert pending.answered_request("1", "101", "at 9") is None
    pending.remember("1", "101", asked)
    later = pending.time.monotonic() + 601
    monkeypatch.setattr(pending.time, "monotonic", lambda: later)
    assert pending.answered_request("1", "101", "at 9") is None


@pytest.mark.parametrize(("chat", "kept"), [("17", "remind me to pay the water bill Friday at 9 am"), ("-100200", None)])
def test_question_from_the_tool_is_kept_only_in_a_chat_with_one_person(chat, kept):
    from hearth_nb.tools.reminders import _add

    said = "I have to pay the water bill Friday, can you remind me that morning at 9?"
    runtime.set_reminder_turn_context(runtime.ReminderTurnContext(chat_id=chat, user_turn_text=said, source_message_id="s"))
    try:
        assert asyncio.run(_add("pay the water bill Friday", due_iso="2025-01-17T09:00:00")) == ASK_WHEN
    finally:
        runtime.set_reminder_turn_context(None)
    assert pending.answered_request(chat, "101", "Friday at 9 am") == kept


@pytest.mark.parametrize(("text", "asks"), [
    ("Can you set a reminder tomorrow at 9 to call Sam?", True),
    ("Remind me tomorrow at 9 to call Sam", False),
])
def test_two_reminder_apps(monkeypatch, tmp_path, text, asks):
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    assert reminder_early._named_apple(_context("1", "101", text, tmp_path)) is asks
