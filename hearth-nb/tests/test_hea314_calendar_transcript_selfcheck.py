"""Synthetic Calendar transcript grading; never instantiates macOS EventKit."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest

from approval_test_helpers import handle_user_reply_with_delivery
from hearth_nb.calendar_write import FakeCalendarWriteBackend, set_calendar_write_backend_for_tests
from hearth_nb.intent_router import route_from_intent
from hearth_nb.turn.handlers.calendar_write_early import CalendarWriteEarlyHandler
from test_hea97_calendar_write_early import _ctx, _env  # noqa: F401 - isolated fixture reuse


@dataclass(frozen=True)
class ExpectedTurn:
    request: str
    reply_marker: str
    pending: bool
    event_titles: tuple[str, ...]


_TURNS = (
    ExpectedTurn("Add an event called Hearth QA Alpha tomorrow at 3pm to the Hearth Test calendar.", "yes", True, ()),
    ExpectedTurn("yes", "Hearth QA Alpha", False, ("Hearth QA Alpha",)),
    ExpectedTurn("Add an event called Hearth QA Beta tomorrow at 4pm to the Hearth Test calendar.", "yes", True, ("Hearth QA Alpha",)),
    ExpectedTurn("no", "Cancelled.", False, ("Hearth QA Alpha",)),
    ExpectedTurn("Book haircut Saturday at 11 on the Hearth Test calendar.", "What time should it start?", False, ("Hearth QA Alpha",)),
    ExpectedTurn("Book haircut Saturday 11am on my Quasar QA calendar", "Which calendar", False, ("Hearth QA Alpha",)),
)


def _grade(turn: ExpectedTurn, reply: str, pending: bool, event_titles: tuple[str, ...]) -> bool:
    return (
        turn.reply_marker.casefold() in reply.casefold()
        and pending is turn.pending
        and event_titles == turn.event_titles
    )


@pytest.mark.parametrize("turn", _TURNS, ids=[str(n) for n in range(1, 7)])
def test_noop_and_right_words_with_wrong_state_fail(turn: ExpectedTurn) -> None:
    assert not _grade(turn, "OK.", False, ())
    if turn.pending or turn.event_titles:
        assert not _grade(turn, turn.reply_marker, False, ())


def test_ordered_synthetic_transcript_and_fresh_store(tmp_path, _env) -> None:
    backend = FakeCalendarWriteBackend(calendar_titles=("Hearth Test",))
    set_calendar_write_backend_for_tests(backend)
    ctx = _ctx(_TURNS[0].request, tmp_path)
    handler = CalendarWriteEarlyHandler()
    for expected in _TURNS:
        ctx.user_text = expected.request
        if expected.request in {"yes", "no"}:
            reply = handle_user_reply_with_delivery(ctx.approval_gate, "1", expected.request) or ""
        else:
            ctx.turn_route = route_from_intent(expected.request)
            result = asyncio.run(handler.handle(ctx))
            reply = result.reply if result is not None else ""
        titles = tuple(ev.title for ev in backend.events.values())
        pending = ctx.approval_gate.has_pending("1")
        assert _grade(expected, reply, pending, titles), (expected, reply, pending, titles)
        assert backend.event_calendars == dict.fromkeys(backend.events, "Hearth Test")
        for event in backend.events.values():
            assert (event.start_local.hour, event.end_local.hour) == (15, 16)

    # Leave a synthetic proposal unresolved before starting the next job.
    ctx.user_text = "Add an event called Hearth QA Gamma tomorrow at 6pm to the Hearth Test calendar."
    ctx.turn_route = route_from_intent(ctx.user_text)
    assert asyncio.run(handler.handle(ctx)) is not None
    assert ctx.approval_gate.has_pending("1")
    repeat_dir = tmp_path / "second-job"
    repeat_dir.mkdir()
    repeat = _ctx(_TURNS[0].request, repeat_dir)
    assert not repeat.approval_gate.has_pending("1")
