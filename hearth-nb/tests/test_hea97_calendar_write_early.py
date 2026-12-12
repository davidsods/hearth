"""HEA-97: clear create requests reach the approval prompt without the model.

On the Mac llama3.2 skipped create_event for "Add interview Tuesday 1pm" in
5 of 5 runs, once replying "You have an interview on Tuesday at 1pm". Hermetic.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.calendar_event_registry import reset_calendar_event_registry_for_tests
from hearth_nb.calendar_write import (
    FakeCalendarWriteBackend,
    reset_calendar_write_backend_for_tests,
    set_calendar_write_backend_for_tests,
)
from hearth_nb.calendar_write_idempotency import reset_calendar_write_idempotency_for_tests
from hearth_nb.intent_router import TurnIntent, route_from_intent
from hearth_nb.tools.calendar_write import CreateEventTool
from hearth_nb.tools.gated import ApprovalGatedTool
from hearth_nb.turn.handlers.calendar_write_early import (
    CalendarWriteEarlyHandler,
    parse_calendar_create_request,
)

TZ = "America/Los_Angeles"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> FakeCalendarWriteBackend:
    monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "true")
    monkeypatch.setenv("HEARTH_NB_CALENDAR_READ_ENABLED", "true")
    monkeypatch.setattr("hearth_nb.reminders.runtime.default_user_timezone", lambda: TZ)
    reset_calendar_write_idempotency_for_tests()
    reset_calendar_event_registry_for_tests()
    backend = FakeCalendarWriteBackend()
    set_calendar_write_backend_for_tests(backend)
    yield backend
    reset_calendar_write_backend_for_tests()


class _Registry:
    def __init__(self, tools: dict) -> None:
        self._tools = tools

    def get(self, name: str):
        return self._tools.get(name)


def _ctx(text: str, tmp_path: Path) -> SimpleNamespace:
    tool = ApprovalGatedTool(
        CreateEventTool(),
        gate=ApprovalGate(PendingApprovalStore(tmp_path / "ap.db")),
        chat_id="1",
        impact=ImpactTag.OUTBOUND,
    )
    return SimpleNamespace(
        user_text=text,
        model_user_text=None,
        doc_view=None,
        file_context=None,
        turn_route=route_from_intent(text),
        registry=_Registry({"create_event": tool}),
        state=SimpleNamespace(tool_results=[]),
        tracing_hook=None,
    )


@pytest.mark.parametrize(
    ("text", "title"),
    [
        ("Add interview Tuesday 1pm", "interview"),
        ("Book haircut Saturday 11am", "haircut"),
        ("Put dentist Tuesday 3pm on my calendar", "dentist"),
        ("Schedule 1:1 Thursday 4pm", "1:1"),
    ],
)
def test_create_request_goes_straight_to_approval(
    text: str, title: str, tmp_path: Path, _env: FakeCalendarWriteBackend
) -> None:
    ctx = _ctx(text, tmp_path)
    handler = CalendarWriteEarlyHandler()
    assert ctx.turn_route.turn_intent == TurnIntent.CALENDAR_WRITE
    assert handler.match(ctx)
    result = asyncio.run(handler.handle(ctx))
    assert result is not None
    assert f"'{title}'" in result.reply
    assert "yes" in result.reply.lower()
    assert "APPROVAL_REQUIRED" not in result.reply
    assert [r.name for r in ctx.state.tool_results] == ["create_event"]
    assert ctx.state.tool_results[0].status == "approval_required"
    assert not _env.events  # nothing written before yes


@pytest.mark.parametrize(
    "text",
    [
        "Move my dentist appointment to Wednesday at 4pm",
        "Schedule a call with Sam",  # no day or time: model asks
        "Put lunch on my calendar Friday",  # no time: model asks
        "Add standup every Monday at 9am",  # recurring
        "Book dinner Friday 7pm and email Sam about it",
        "Remind me tomorrow at 9am to call Mom",
    ],
)
def test_other_requests_fall_through_to_the_model(text: str, tmp_path: Path) -> None:
    assert not CalendarWriteEarlyHandler().match(_ctx(text, tmp_path))


def test_flag_off_does_not_match(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _ctx("Book haircut Saturday 11am", tmp_path)
    monkeypatch.delenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", raising=False)
    assert not CalendarWriteEarlyHandler().match(ctx)


def test_parse_keeps_location() -> None:
    args = parse_calendar_create_request("Book dinner Friday 7pm at Nopa", tz_name=TZ)
    assert args is not None
    assert args["location"] == "Nopa"


@pytest.mark.parametrize(
    "text",
    ["Schedule a call with Sam", "Book a meeting with the landlord", "Set up an appointment with Dr. Lee"],
)
def test_untimed_event_requests_still_route_to_calendar_write(text: str) -> None:
    assert route_from_intent(text).turn_intent == TurnIntent.CALENDAR_WRITE


@pytest.mark.parametrize("text", ["Book a flight to Denver", "Add eggs to the grocery list", "Make dinner"])
def test_non_event_requests_do_not_route_to_calendar_write(text: str) -> None:
    assert route_from_intent(text).turn_intent != TurnIntent.CALENDAR_WRITE


def test_named_calendar_and_called_title_from_roundtrip_case() -> None:
    args = parse_calendar_create_request(
        "Add an event called Hearth Test Write 2 tomorrow at 4pm to my Hearth Test calendar.",
        tz_name=TZ,
    )
    assert args is not None
    assert args["title"] == "Hearth Test Write 2"
    assert args["calendar"] == "Hearth Test"


def test_plain_my_calendar_names_no_calendar() -> None:
    args = parse_calendar_create_request(
        "Add an event called Hearth Test Write tomorrow at 3pm to my calendar.", tz_name=TZ
    )
    assert args is not None
    assert args["title"] == "Hearth Test Write"
    assert "calendar" not in args


def test_unknown_named_calendar_asks_and_writes_nothing(
    tmp_path: Path, _env: FakeCalendarWriteBackend
) -> None:
    ctx = _ctx("Book haircut Saturday 11am on my Gym calendar", tmp_path)
    handler = CalendarWriteEarlyHandler()
    assert handler.match(ctx)
    result = asyncio.run(handler.handle(ctx))
    assert result is not None
    assert "Which calendar" in result.reply
    assert "yes" not in result.reply.lower()
    assert not _env.events


def test_named_calendar_reaches_approval(tmp_path: Path, _env: FakeCalendarWriteBackend) -> None:
    ctx = _ctx("Book haircut Saturday 11am on my Home calendar", tmp_path)
    result = asyncio.run(CalendarWriteEarlyHandler().handle(ctx))
    assert result is not None
    assert "Calendar: Home" in result.reply


@pytest.mark.parametrize(
    ("text", "title"),
    [
        ("Can you schedule dinner with Sam tomorrow at 7pm?", "dinner with Sam"),
        ("Could you please book haircut Saturday 11am", "haircut"),
        ("Please put dentist Tuesday 3pm on my calendar", "dentist"),
    ],
)
def test_polite_lead_is_not_part_of_the_title(text: str, title: str) -> None:
    # On the Mac both models' approval prompt read "I'll schedule 'Can you
    # schedule dinner with Sam'" before this.
    args = parse_calendar_create_request(text, tz_name=TZ)
    assert args is not None
    assert args["title"] == title
