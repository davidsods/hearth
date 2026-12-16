"""HEA-97: create_event start/title come from the user's words, not the model's
guess. The model has no clock (llama3.2 sent 2023 dates on the Mac). Hermetic."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.calendar_event_registry import reset_calendar_event_registry_for_tests
from hearth_nb.calendar_write import (
    FakeCalendarWriteBackend,
    ground_create_event_kwargs,
    reset_calendar_write_backend_for_tests,
    set_calendar_write_backend_for_tests,
)
from hearth_nb.calendar_write_idempotency import reset_calendar_write_idempotency_for_tests
from hearth_nb.reminders.runtime import ReminderTurnContext, set_reminder_turn_context
from hearth_nb.tools.calendar_write import CreateEventTool
from hearth_nb.tools.gated import ApprovalGatedTool

TZ = "America/Los_Angeles"
REF = datetime(2026, 12, 7, 18, 0, tzinfo=ZoneInfo("UTC"))  # Mon Dec 7, 10:00 PT


def _ground(user_text: str, **kwargs: object) -> dict:
    return ground_create_event_kwargs(dict(kwargs), user_text=user_text, tz_name=TZ, reference_utc=REF)


def test_wrong_year_start_is_replaced_by_user_words() -> None:
    out = _ground(
        "Book haircut Saturday 11am",
        title="Book haircut Saturday 11am",
        start="2023-03-11T11:00:00",
        end="2023-03-11T12:00:00",
    )
    assert out["start"] == "2026-12-12T11:00:00-08:00"
    assert out["end"] == "2026-12-12T12:00:00-08:00"
    assert out["title"] == "haircut"


def test_model_duration_is_kept_when_start_moves() -> None:
    out = _ground(
        "Schedule dinner tomorrow at 7pm",
        title="Dinner",
        start="2023-03-11T19:00:00",
        end="2023-03-11T20:30:00",
    )
    assert out["start"] == "2026-12-08T19:00:00-08:00"
    assert out["end"] == "2026-12-08T20:30:00-08:00"
    assert out["title"] == "Dinner"


def test_duration_minutes_is_kept_and_end_dropped() -> None:
    out = _ground(
        "Schedule dinner tomorrow at 7pm",
        title="Dinner",
        start="2023-03-11T19:00:00",
        duration_minutes=45,
    )
    assert out["start"] == "2026-12-08T19:00:00-08:00"
    assert "end" not in out or not out["end"]
    assert out["duration_minutes"] == 45


def test_correct_model_start_is_left_alone() -> None:
    kwargs = {
        "title": "Dentist",
        "start": "2026-12-08T15:00:00-08:00",
        "end": "2026-12-08T15:30:00-08:00",
    }
    assert _ground("Put dentist Tuesday 3pm on my calendar", **kwargs) == kwargs


def test_descriptive_model_title_is_kept() -> None:
    out = _ground(
        "Book haircut Saturday 11am",
        title="Haircut at Supercuts",
        start="2023-03-11T11:00:00",
    )
    assert out["title"] == "Haircut at Supercuts"


@pytest.mark.parametrize(
    "user_text",
    ["Schedule a call with Sam", "yes", "Add lunch with Sam on my calendar"],
)
def test_unparseable_user_text_changes_nothing(user_text: str) -> None:
    kwargs = {"title": "Call", "start": "2026-12-09T10:00:00-08:00"}
    assert _ground(user_text, **kwargs) == kwargs


@pytest.fixture
def fake_backend() -> FakeCalendarWriteBackend:
    reset_calendar_write_idempotency_for_tests()
    reset_calendar_event_registry_for_tests()
    backend = FakeCalendarWriteBackend()
    set_calendar_write_backend_for_tests(backend)
    yield backend
    reset_calendar_write_backend_for_tests()
    set_reminder_turn_context(None)


def test_gated_create_shows_grounded_date_in_approval(
    fake_backend: FakeCalendarWriteBackend, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "true")
    monkeypatch.setattr("hearth_nb.reminders.runtime.default_user_timezone", lambda: TZ)
    monkeypatch.setattr("hearth_nb.calendar_write._now_utc", lambda: REF)

    async def _run() -> str:
        set_reminder_turn_context(ReminderTurnContext(chat_id="1", user_turn_text="Book haircut Saturday 11am"))
        tool = ApprovalGatedTool(
            CreateEventTool(),
            gate=ApprovalGate(PendingApprovalStore(tmp_path / "ap.db")),
            chat_id="1",
            impact=ImpactTag.OUTBOUND,
        )
        return str(await tool.execute(title="Book haircut Saturday 11am", start="2023-03-11T11:00:00"))

    out = asyncio.run(_run())
    assert "APPROVAL_REQUIRED" in out
    assert "December 12, 2026" in out
    assert "'haircut'" in out
    assert not fake_backend.events
