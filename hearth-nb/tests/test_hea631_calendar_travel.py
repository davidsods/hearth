"""Synthetic typed turns, no channel delivery, native calendar, mapping or model."""

import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
import yaml

from hearth_nb import calendar_read, calendar_travel, connection_scopes
from hearth_nb.app import chat, load_settings
from hearth_nb.calendar_read import CalendarEvent, FakeCalendarBackend
from hearth_nb.turn.handlers.agent_loop import AgentLoopHandler
from hearth_nb.turn.protocol import HandlerResult

CASE = yaml.safe_load((Path(__file__).resolve().parents[2] / "evals/features/hea631-calendar-travel.yaml")
                      .read_text())["cases"][0]
ASK = CASE["inputs"]["prompt"]
PLAIN = "Can I make it today from 10:00 to 10:20 with 25 min travel and 10 min buffer?"
EXPECTED = CASE["evaluators"][0]["HearthBehaviorCheck"]["exact_text"]
ZONE = ZoneInfo("America/Toronto")
END = datetime(2026, 3, 13, 10, tzinfo=ZONE)
FIRST = CalendarEvent("Sensitive", END - timedelta(hours=12), END, location="Private")
SECOND = CalendarEvent("Other", END.replace(minute=20), END.replace(hour=11))


@pytest.fixture
def turn(tmp_path, monkeypatch):
    for key, value in {
        "HEARTH_DATA_DIR": str(tmp_path), "HEARTH_TELEGRAM_ALLOWED_CHAT_IDS": "101",
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:1/v1", "HEARTH_TRACING": "0",
        "HEARTH_NB_CONNECTION_SCOPES": "1", "HEARTH_NB_CALENDAR_READ_ENABLED": "1",
        "HEARTH_NB_CALENDAR_FREE_TIME_ENABLED": "1",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(calendar_travel, "_today", lambda zone: END.date())
    monkeypatch.setenv("HEARTH_USER_TIMEZONE", ZONE.key)
    monkeypatch.setattr(connection_scopes, "selection", lambda key: {"id": "synthetic"} if key == "calendar" else None)
    backend = FakeCalendarBackend([FIRST, SECOND])
    backend.list_events = Mock(wraps=backend.list_events)
    monkeypatch.setattr(calendar_read, "_TEST_BACKEND", backend)
    settings = load_settings()

    async def no_model(*args, **kwargs):
        pytest.fail("Unexpected model fallback")

    monkeypatch.setattr(AgentLoopHandler, "handle", no_model)
    monkeypatch.setattr("hearth_nb.intent_router_ollama.classify_turn_intent_ollama", no_model)

    def ask(prompt=ASK, **kwargs):
        args = dict(chat_id="101", user_id="101", trace_channel="telegram", prefetch_eligible=True)
        return asyncio.run(chat(prompt, settings=settings, **(args | kwargs)))

    return ask, backend


def test_selected_boundary_reads(turn):
    ask, backend = turn
    assert ask() == EXPECTED
    assert backend.list_events.call_count == 2
    for call in backend.list_events.call_args_list:
        assert call.kwargs["end"] - call.kwargs["start"] == timedelta(seconds=1)


def test_supplied_times(turn):
    ask, backend = turn
    assert ask(PLAIN) == EXPECTED
    assert "Exact fit" in ask(PLAIN.replace("10:20", "10:35"))
    assert "10 min spare" in ask(PLAIN.replace("10:20", "10:45"))
    backend.list_events.assert_not_called()


@pytest.mark.parametrize("change", [{"declined": True}, {"busy": False}, {"all_day": True}])
def test_exclusions(turn, change):
    ask, backend = turn
    backend._events = (replace(FIRST, **change), SECOND)
    assert "one busy appointment" in ask()


def test_ambiguity_and_denial(turn):
    ask, backend = turn
    backend._events += (replace(FIRST, title="Duplicate"),)
    assert "one busy appointment" in ask()
    backend.permission = "unavailable"
    assert "couldn't verify" in ask()


@pytest.mark.parametrize("args", [
    {"user_id": "202"}, {"chat_id": "-101"}, {"user_id": "202", "chat_id": "202"},
    {"user_id": None}, {"prefetch_eligible": False}, {"trace_channel": "hearth-nb"},
    {"reply_target_text": "quoted"}, {"model_user_text": "forwarded"},
    {"prior_messages": [("user", "context")]}, {"uploaded_file_context": "file"},
])
def test_no_read_without_typed_owner(turn, args):
    ask, backend = turn
    assert "private owner" in ask(**args)
    backend.list_events.assert_not_called()


@pytest.mark.parametrize("text", ['"' + ASK + '"', ASK + " Also send a message.",
                                  ASK.replace("25 min travel and ", ""), ASK.replace("10:20", "10:60")])
def test_no_read_ambiguous_or_mixed(turn, text):
    ask, backend = turn
    response = ask(text)
    assert "24-hour" in response or "capability isn't available" in response
    assert "Leave by" not in response
    backend.list_events.assert_not_called()


def test_unselected(turn, monkeypatch):
    ask, backend = turn
    monkeypatch.setattr(connection_scopes, "selection", lambda key: None)
    assert "couldn't verify" in ask()
    backend.list_events.assert_not_called()


def test_general_and_scheduled_do_not_use_travel(turn, monkeypatch):
    from hearth_nb.scheduled_tasks.guard import scheduled_run
    ask, backend = turn

    async def boundary(self, ctx):
        assert not ctx.registry.has("list_calendar_events")
        return HandlerResult(reply="agent boundary", remember_history=False)

    monkeypatch.setattr(AgentLoopHandler, "handle", boundary)
    async def no_intent(*args, **kwargs):
        return None

    monkeypatch.setattr("hearth_nb.intent_router_ollama.classify_turn_intent_ollama", no_intent)
    assert "agent boundary" in ask("How do travel buffers work?")
    with scheduled_run():
        assert "agent boundary" in ask()
    backend.list_events.assert_not_called()


def test_scopes_off_and_restricted_route(turn, monkeypatch):
    from hearth_nb.turn_policy import TurnRoute
    ask, backend = turn
    assert "couldn't verify" in ask(turn_route=TurnRoute(tool_profile="none"))
    monkeypatch.setattr(connection_scopes, "enabled", lambda: False)
    assert "couldn't verify" in ask()
    backend.list_events.assert_not_called()


def test_first_hand_text_only(turn):
    from hearth_nb.send_turn import media_caption_turn
    ask, backend = turn
    with media_caption_turn():
        assert "private owner" in ask()
    backend.list_events.assert_not_called()


def test_ambiguous_fold(turn, monkeypatch):
    ask, backend = turn
    monkeypatch.setattr(calendar_travel, "_today", lambda zone: date(2026, 11, 1))
    assert "ambiguous" in ask(ASK.replace("10:00", "01:00"))
    backend.list_events.assert_not_called()


def test_selection_revoked_between_queries(turn, monkeypatch):
    ask, backend = turn
    monkeypatch.setattr(connection_scopes, "selection",
                        lambda key: None if backend.list_events.called else {"id": "synthetic"})
    assert "couldn't verify" in ask()
    assert backend.list_events.call_count == 1


def test_no_calendar_permission_needed_for_supplied_times(turn, monkeypatch):
    ask, backend = turn
    monkeypatch.setenv("HEARTH_NB_CALENDAR_READ_ENABLED", "0")
    assert "can't read your calendar" in ask()
    assert ask(PLAIN) == EXPECTED
    backend.list_events.assert_not_called()


def test_missing_zone(turn, monkeypatch):
    ask, backend = turn
    monkeypatch.delenv("HEARTH_USER_TIMEZONE")
    assert "time zone" in ask()
    backend.list_events.assert_not_called()


def test_off_by_default(turn, monkeypatch):
    monkeypatch.delenv("HEARTH_NB_CALENDAR_FREE_TIME_ENABLED")
    assert not calendar_travel.travel_question(ASK)
