"""HEA-436: synthetic invite fields and meeting choices."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
import yaml
from nanobot.channels.telegram import runtime as telegram_runtime

from hearth_nb import app
from hearth_nb.calendar_read import (
    CalendarEvent,
    FakeCalendarBackend,
    reset_calendar_backend_for_tests,
    set_calendar_backend_for_tests,
)
from hearth_nb.google.calendar_sanitize import wrap_untrusted_calendar_text
from hearth_nb.integrity_hook import TurnIntegrityState
from hearth_nb.meeting_prep import FLAG, WORD_LIMIT, build_meeting_prep_brief, word_count
from hearth_nb.reminders.runtime import default_user_timezone
from hearth_nb.thread_history import ThreadHistory
from hearth_nb.tools import apple_notes
from hearth_nb.turn.handlers import meeting_prep as handler_module
from hearth_nb.turn.handlers.meeting_prep import MeetingPrepHandler
from hearth_nb.turn.protocol import HandlerResult
from hearth_nb_dev.eval.calendar_fixture import apply_calendar_eval_fixture

_PREP = "Prep me for my 2pm"
_DATASET = Path(__file__).resolve().parents[2] / "evals/features/hea436-meeting-prep-calendar.yaml"
_CASES = yaml.safe_load(_DATASET.read_text(encoding="utf-8"))["cases"]


@pytest.fixture(autouse=True)
def synthetic_calendar(monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv("HEARTH_NB_GOOGLE_CONNECT_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "0")
    set_calendar_backend_for_tests(FakeCalendarBackend())
    yield
    reset_calendar_backend_for_tests()


def _context(tmp_path, text, *, message_id=100, **overrides):
    fields = dict(
        settings=SimpleNamespace(data_dir=tmp_path, ollama_num_ctx=8192),
        user_text=text,
        trace_channel="telegram",
        chat_id="synthetic-chat",
        user_id="synthetic-user",
        source_message_id=str(message_id),
        history=None,
        model_user_text=None,
        doc_view=None,
        file_context=None,
        state=TurnIntegrityState(user_text=text),
        tracing_hook=Mock(),
        handler_notes={},
    )
    return SimpleNamespace(**(fields | overrides))


def _turn(handler, ctx):
    assert handler.match(ctx)
    result = asyncio.run(handler.handle(ctx))
    assert result is not None and result.carry_untrusted
    ctx.tracing_hook.record_deterministic_tool.assert_called_once_with(
        "meeting_prep_brief", result=result.reply
    )
    return result.reply


@pytest.mark.parametrize("case", _CASES, ids=lambda case: case["name"])
def test_feature_dataset(case, tmp_path):
    assert apply_calendar_eval_fixture(case["metadata"])
    handler = MeetingPrepHandler()
    for prompt in case["inputs"].get("preturns", []):
        assert "Which meeting" in _turn(handler, _context(tmp_path, prompt))
    reply = _turn(handler, _context(tmp_path, case["inputs"]["prompt"], message_id=102))
    behavior = case["evaluators"][1]["HearthBehaviorCheck"]
    assert all(needle in reply for needle in behavior["require_substrings"])
    assert all(needle not in reply for needle in behavior["forbid_substrings"])
    assert not list(tmp_path.iterdir())
    if case["name"] == "no-invite-agenda-or-link":
        assert reply == (
            "Meeting prep: 'Launch review' — 2:00 PM – 3:00 PM (source: calendar)\n"
            "Attending: (no attendees listed on the event)"
        )
    if case["name"] == "same-title-time-and-room-show-distinct-agendas":
        _, first, second = reply.splitlines()
        assert first.startswith("1. Planning") and first.endswith("Agenda: Review hiring.")
        assert second.startswith("2. Planning") and second.endswith("Agenda: Review budget.")
    if case["name"] == "same-title-time-and-room-show-distinct-attendees":
        _, first, second = reply.splitlines()
        assert first.startswith("1. Planning") and first.endswith("Attendees: Ada Tester")
        assert second.startswith("2. Planning") and second.endswith("Attendees: Lin Tester")


def test_choice_is_scoped_validated_and_consumed(tmp_path):
    assert apply_calendar_eval_fixture(_CASES[2]["metadata"])
    handler = MeetingPrepHandler()
    assert not handler.match(_context(tmp_path, "2"))
    _turn(handler, _context(tmp_path, _PREP))
    assert not handler.match(_context(tmp_path, "2", message_id=102, chat_id="other-chat"))
    assert not handler.match(_context(tmp_path, "2", message_id=102, user_id="other-user"))
    assert not handler.match(_context(tmp_path, "2", message_id=102, trace_channel="other-channel"))
    assert not handler.match(_context(tmp_path / "other-dir", "2", message_id=102))
    assert not handler.match(_context(tmp_path, "2", message_id=102, file_context="attachment"))
    assert not handler.match(_context(tmp_path, "2 PM works", message_id=102))
    assert "Please pick a number from 1 to 2" in _turn(handler, _context(tmp_path, "3", message_id=102))
    # Pick the displayed event even if the calendar order changes between turns.
    assert apply_calendar_eval_fixture({"calendar_eval_events": [
        {"title": "New meeting", "day_offset": 0, "hour": 14}
    ]})
    assert "Meeting prep: 'Roadmap review'" in _turn(handler, _context(tmp_path, "option 2", message_id=104))
    assert not handler.match(_context(tmp_path, "2", message_id=104))


@pytest.mark.parametrize("user_id", ["", None, " ", "1087968824", "777000"])
def test_unattributable_senders_cannot_store_or_select(tmp_path, user_id):
    assert apply_calendar_eval_fixture(_CASES[2]["metadata"])
    handler = MeetingPrepHandler()
    first_sender = _context(tmp_path, _PREP, user_id=user_id)
    reply = _turn(handler, first_sender)
    assert "Which meeting" in reply and "Reply with its number" not in reply
    assert not handler._pending

    # Two real people in the same chat can arrive with the same unattributable ID.
    second_sender = _context(tmp_path, "2", message_id=102, user_id=user_id)
    assert not handler.match(second_sender)
    assert asyncio.run(handler.handle(second_sender)) is None
    second_sender.tracing_hook.record_deterministic_tool.assert_not_called()

    _turn(handler, _context(tmp_path, _PREP, message_id=104))
    assert not handler.match(_context(tmp_path, "2", message_id=106, user_id=user_id))
    assert "Meeting prep: 'Roadmap review'" in _turn(handler, _context(tmp_path, "2", message_id=106))


@pytest.mark.parametrize("bot_replied", [False, True])
def test_choice_is_stale_after_switching_topics(tmp_path, bot_replied):
    assert apply_calendar_eval_fixture(_CASES[2]["metadata"])
    handler = MeetingPrepHandler()
    _turn(handler, _context(tmp_path, _PREP))

    # An unrelated turn can bypass this handler entirely, even if it gets no bot reply.
    switch = _context(tmp_path, "Switch topics.", message_id=102)
    later = _context(tmp_path, "2", message_id=int(switch.source_message_id) + 1 + bot_replied)
    assert not handler.match(later)
    assert asyncio.run(handler.handle(later)) is None


def test_telegram_choice_immediately_after_split_list(tmp_path):
    limit = telegram_runtime.TELEGRAM_MAX_MESSAGE_LEN
    assert apply_calendar_eval_fixture({"calendar_eval_events": [
        {"title": title, "day_offset": 0, "hour": 14, "location": room * (limit // 2)}
        for title, room in [("Design review", "A"), ("Roadmap review", "B")]
    ]})
    handler = MeetingPrepHandler()
    reply = _turn(handler, _context(tmp_path, _PREP))
    chunks = telegram_runtime._split_telegram_markdown(reply, limit)
    assert len(chunks) == 2
    assert "1. Design review" in chunks[0] and "2. Roadmap review" in chunks[1]
    assert not handler.match(_context(tmp_path, "2", message_id=102))
    assert not handler.match(_context(tmp_path, "2", message_id=104))
    assert "Meeting prep: 'Roadmap review'" in _turn(handler, _context(tmp_path, "2", message_id=103))


@pytest.mark.parametrize("switch_topics", [False, True])
def test_choice_requires_previous_completed_turn_on_direct_chat(tmp_path, switch_topics):
    assert apply_calendar_eval_fixture(_CASES[2]["metadata"])
    history = ThreadHistory(tmp_path, "synthetic-chat", 8192)
    history.append("Hello.", "Hi there!")
    handler = MeetingPrepHandler()
    first = _context(tmp_path, _PREP, trace_channel="hearth-nb", history=history)
    history.append(first.user_text, _turn(handler, first), untrusted=True)
    if switch_topics:
        history.append("Switch topics.", "Sure, what shall we discuss?")
    choice = _context(tmp_path, "2", trace_channel="hearth-nb", history=history)
    if switch_topics:
        assert not handler.match(choice)
    else:
        assert "Meeting prep: 'Roadmap review'" in _turn(handler, choice)


@pytest.mark.parametrize("history_enabled", [False, True])
@pytest.mark.parametrize("intervening_note", [False, True])
def test_direct_choice_with_optional_apple_notes_turn(
    tmp_path, monkeypatch, history_enabled, intervening_note,
):
    assert apply_calendar_eval_fixture(_CASES[2]["metadata"])
    monkeypatch.setenv(handler_module.CHOICE_DELIVERY_FLAG, "1")
    monkeypatch.setenv(apple_notes.FLAG, "1")
    monkeypatch.setattr(apple_notes, "_invoke", lambda _: {"text": "Synthetic note body", "truncated": False})
    monkeypatch.setattr(app, "set_home_path", lambda _: None)
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")

    async def fallback(self, ctx):
        return HandlerResult(reply="Synthetic fallback.")

    monkeypatch.setattr("hearth_nb.turn.handlers.agent_loop.AgentLoopHandler.handle", fallback)
    settings = app.HearthSettings(
        data_dir=tmp_path, ollama_base_url="http://127.0.0.1:11434", ollama_model="synthetic",
        ollama_num_ctx=8192, ollama_api_key="", ollama_keep_alive="0", ollama_preload_on_startup=False,
        ollama_reasoning_effort=None, thread_history_enabled=history_enabled, tracing_enabled=False,
    )
    chat = dict(settings=settings, chat_id="synthetic-chat", user_id="synthetic-user", tool_pool=[])
    assert "Reply with its number." in asyncio.run(app.chat(_PREP, **chat))
    history = ThreadHistory(tmp_path / "nb", "synthetic-chat", 8192)
    before = history.messages(8192)
    assert bool(before) is history_enabled
    if intervening_note:
        note = asyncio.run(app.chat("Read Apple note x-coredata://TEST/ICNote/p1.", **chat))
        assert "Synthetic note body" in note
        assert history.messages(8192) == before
    reply = asyncio.run(app.chat("2", **chat))
    expected = "Synthetic fallback." if intervening_note else "Meeting prep: 'Roadmap review'"
    assert expected in reply


def test_direct_choice_delivery_defaults_off(tmp_path, monkeypatch):
    monkeypatch.delenv(handler_module.CHOICE_DELIVERY_FLAG, raising=False)
    assert handler_module.begin_direct_meeting_turn(tmp_path, "hearth-nb", "chat") is None


def test_expired_and_disabled_choices_do_not_match(tmp_path, monkeypatch):
    now = 100.0
    monkeypatch.setattr(handler_module, "monotonic", lambda: now)
    assert apply_calendar_eval_fixture(_CASES[2]["metadata"])
    handler = MeetingPrepHandler()
    _turn(handler, _context(tmp_path, _PREP))
    monkeypatch.setenv(FLAG, "0")
    assert not handler.match(_context(tmp_path, "2", message_id=102))
    monkeypatch.setenv(FLAG, "1")
    now += 301
    assert not handler.match(_context(tmp_path, "2", message_id=102))


def test_new_prep_replaces_pending_choice(tmp_path):
    assert apply_calendar_eval_fixture(_CASES[2]["metadata"])
    handler = MeetingPrepHandler()
    _turn(handler, _context(tmp_path, _PREP))
    assert apply_calendar_eval_fixture(_CASES[1]["metadata"])
    assert "Meeting prep: 'Launch review'" in _turn(handler, _context(tmp_path, _PREP, message_id=102))
    assert not handler.match(_context(tmp_path, "2", message_id=102))


@pytest.mark.parametrize("older_has_choices", [False, True])
def test_older_direct_prep_preserves_newer_pending_choices(tmp_path, monkeypatch, older_has_choices):
    monkeypatch.setenv(handler_module.CHOICE_DELIVERY_FLAG, "1")
    handler = MeetingPrepHandler()

    def begin(text):
        ctx = _context(tmp_path, text, trace_channel="hearth-nb")
        turn = handler_module.begin_direct_meeting_turn(tmp_path, ctx.trace_channel, ctx.chat_id)
        assert turn is not None
        ctx.handler_notes["meeting_choice_turn"] = turn
        return ctx, turn[0]

    # Turn order is recorded before either turn reaches the meeting prep handler.
    older, _ = begin(_PREP)
    newer, newer_position = begin(_PREP)
    assert apply_calendar_eval_fixture(_CASES[2]["metadata"])
    newer_reply = _turn(handler, newer)
    assert "Reply with its number." in newer_reply
    newer_position.complete(newer_reply)

    older_titles = ["Older meeting", "Another older meeting"] if older_has_choices else ["Older meeting"]
    assert apply_calendar_eval_fixture({"calendar_eval_events": [
        {"title": title, "day_offset": 0, "hour": 14} for title in older_titles
    ]})
    older_reply = _turn(handler, older)
    assert "Older meeting" in older_reply
    assert "Reply with its number." not in older_reply

    selection, _ = begin("2")
    assert "Meeting prep: 'Roadmap review'" in _turn(handler, selection)


def test_named_and_next_meeting_matches(tmp_path):
    ref = datetime(2026, 12, 10, 13, tzinfo=ZoneInfo(default_user_timezone()))
    start = ref + timedelta(hours=1)
    end = start + timedelta(hours=1)
    set_calendar_backend_for_tests(FakeCalendarBackend([
        CalendarEvent("Planning", start, end, location="Room A"),
        CalendarEvent("Planning", start, end, location="Room B"),
        CalendarEvent("Later", end, end + timedelta(hours=1)),
    ]))
    for prompt in ("Prep me for my planning meeting", "Prep me for my next meeting"):
        reply = build_meeting_prep_brief(prompt, data_dir=tmp_path, reference_utc=ref)
        assert "1. Planning" in reply and "Room A" in reply
        assert "2. Planning" in reply and "Room B" in reply
        assert "Later" not in reply


def test_name_only_matches_across_days(tmp_path):
    ref = datetime(2026, 12, 10, 13, tzinfo=ZoneInfo(default_user_timezone()))
    start = ref + timedelta(hours=1)
    end = start + timedelta(hours=1)
    tomorrow = timedelta(days=1)
    set_calendar_backend_for_tests(FakeCalendarBackend([
        CalendarEvent("Planning", start, end),
        CalendarEvent("Planning", start + tomorrow, end + tomorrow),
    ]))
    prompt = "Prep me for my planning meeting"
    reply = build_meeting_prep_brief(prompt, data_dir=tmp_path, reference_utc=ref)
    assert "1. Planning — Thu, Dec 10" in reply and "2. Planning — Fri, Dec 11" in reply
    assert "Meeting prep:" not in reply
    today = build_meeting_prep_brief(f"{prompt} today", data_dir=tmp_path, reference_utc=ref)
    assert "Meeting prep: 'Planning'" in today and "Which meeting" not in today


def test_fenced_invite_and_long_agenda(tmp_path):
    ref = datetime(2026, 12, 10, 13, tzinfo=ZoneInfo(default_user_timezone()))
    set_calendar_backend_for_tests(FakeCalendarBackend([
        CalendarEvent(
            "Planning",
            ref + timedelta(hours=1),
            ref + timedelta(hours=2),
            notes=wrap_untrusted_calendar_text("Review timeline " + "detail " * 300, nonce="abcd"),
            url=wrap_untrusted_calendar_text("https://meet.example.com/planning", nonce="abcd"),
        )
    ]))
    reply = build_meeting_prep_brief(_PREP, data_dir=tmp_path, reference_utc=ref)
    assert "Review timeline" in reply and "https://meet.example.com/planning" in reply
    assert "HEARTH_UNTRUSTED_CALENDAR" not in reply
    assert "Attending:" in reply
    assert word_count(reply) <= WORD_LIMIT
