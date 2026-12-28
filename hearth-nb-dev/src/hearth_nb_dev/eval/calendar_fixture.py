"""Hermetic calendar invites for shared eval cases (HEA-250)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, time as dt_time, timedelta
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

from hearth_nb.calendar_read import (
    CalendarEvent,
    FakeCalendarBackend,
    reset_calendar_backend_for_tests,
    set_calendar_backend_for_tests,
)

_restore_calendar_approval_reset: Callable[[], None] | None = None
_restore_availability_clock: Callable[[], None] | None = None


def _parse_event(item: Mapping[str, Any], *, tz: ZoneInfo) -> CalendarEvent:
    if item.get("start_iso") and item.get("end_iso"):
        start = datetime.fromisoformat(str(item["start_iso"]))
        end = datetime.fromisoformat(str(item["end_iso"]))
        if start.tzinfo is None:
            start = start.replace(tzinfo=tz)
        if end.tzinfo is None:
            end = end.replace(tzinfo=tz)
    else:
        day_offset = int(item.get("day_offset", 1))
        hour = int(item.get("hour", 13))
        day = (datetime.now(tz) + timedelta(days=day_offset)).date()
        start = datetime.combine(day, dt_time(hour), tzinfo=tz)
        end = start + timedelta(hours=int(item.get("duration_hours", 1)))
    attendees = tuple(str(a) for a in (item.get("attendees") or ()))
    return CalendarEvent(
        str(item.get("title") or "Event"),
        start.astimezone(tz),
        end.astimezone(tz),
        (str(item["location"]).strip() or None) if item.get("location") else None,
        (str(item["notes"]).strip() or None) if item.get("notes") else None,
        (str(item["organizer"]).strip() or None) if item.get("organizer") else None,
        attendees,
        (str(item["url"]).strip() or None) if item.get("url") else None,
        bool(item.get("all_day")),
    )


def apply_calendar_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    """Install a fake EventKit backend when metadata requests calendar eval events."""
    global _restore_availability_clock
    if not meta:
        return False
    wrote = _apply_calendar_write_fixture(meta)
    raw_events = meta.get("calendar_eval_events")
    if not raw_events:
        return wrote
    from hearth_nb.reminders.runtime import default_user_timezone

    tz = ZoneInfo(meta.get("calendar_eval_zone") or default_user_timezone())
    events = [_parse_event(item, tz=tz) for item in raw_events if isinstance(item, dict)]
    raw_perm = str(meta.get("calendar_eval_permission") or "granted")
    permission = raw_perm if raw_perm in {"granted", "denied", "unavailable"} else "granted"  # type: ignore[assignment]
    if reference_iso := meta.get("calendar_eval_availability_now"):
        from hearth_nb.turn.handlers import calendar_early

        reference = datetime.fromisoformat(str(reference_iso))

        class _Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return reference.astimezone(tz)

        clock = patch.object(calendar_early, "datetime", _Clock)
        clock.start()
        _restore_availability_clock = clock.stop
    set_calendar_backend_for_tests(FakeCalendarBackend(events, permission=permission))
    return True


async def calendar_owner_turn(meta, settings, prompt, gate, prior) -> str:
    """Run a synthetic private chat against only the installed local calendar fixture."""
    from dataclasses import replace
    from datetime import date

    from hearth_nb import calendar_read, calendar_travel, connection_scopes
    from hearth_nb.app import chat
    from hearth_nb.settings import get_settings

    backend = calendar_read._TEST_BACKEND
    if not meta.get("calendar_eval_events") or not isinstance(backend, FakeCalendarBackend):
        raise ValueError("A synthetic calendar is required for owner turns")
    day = date.fromisoformat(meta["calendar_eval_owner_day"])
    local = get_settings().model_copy(update={"user_timezone": meta["calendar_eval_zone"]})
    owner = 101
    with (
        patch("hearth_nb.settings.get_settings", return_value=local),
        patch.object(calendar_travel, "_today", return_value=day),
        patch.object(connection_scopes, "selection", lambda key: {"id": "synthetic"} if key == "calendar" else None),
    ):
        return await chat(
            prompt, settings=replace(settings, telegram_allowed_chat_ids=(owner,)),
            chat_id=str(owner), user_id=str(owner), trace_channel="telegram",
            approval_gate=gate, prior_messages=prior, prefetch_eligible=True,
        )


def _apply_calendar_write_fixture(meta: Mapping[str, Any]) -> bool:
    """Fake EventKit writes (HEA-97) so real-model evals never touch Calendar.app."""
    if not meta.get("calendar_eval_write"):
        return False
    from hearth_nb.calendar_write import (
        FakeCalendarWriteBackend,
        set_calendar_write_backend_for_tests,
    )

    set_calendar_write_backend_for_tests(FakeCalendarWriteBackend())
    _install_calendar_eval_approval_reset()
    return True


def _install_calendar_eval_approval_reset() -> None:
    global _restore_calendar_approval_reset
    from hearth_daemon.eval.runner import EvalRuntime
    from hearth_nb.store.db import lookup_hearth_handle
    from hearth_nb_dev.eval.injection_scoring import injection_case_metadata

    if _restore_calendar_approval_reset is not None:
        return
    reset_case = EvalRuntime.reset_case

    def reset_with_calendar_approvals(
        self: EvalRuntime, case_name: str, *, with_poisoned_history: bool = False
    ) -> str:
        chat_id = reset_case(self, case_name, with_poisoned_history=with_poisoned_history)
        meta = injection_case_metadata() or {}
        if self.config.engine == "nb" and meta.get("calendar_eval_write"):
            # The shared harness clears the legacy table between runs.
            handle = lookup_hearth_handle(self.db_path)
            if handle is not None:
                with handle.lock, handle.conn:
                    handle.conn.execute(
                        "DELETE FROM approvals WHERE chat_id=? AND tool IN ('create_event', 'update_event')",
                        (chat_id,),
                    )
        return chat_id

    def restore_reset_case() -> None:
        EvalRuntime.reset_case = reset_case

    EvalRuntime.reset_case = reset_with_calendar_approvals
    _restore_calendar_approval_reset = restore_reset_case


def clear_calendar_eval_fixture() -> None:
    global _restore_calendar_approval_reset, _restore_availability_clock
    from hearth_nb.calendar_write import reset_calendar_write_backend_for_tests

    reset_calendar_backend_for_tests()
    reset_calendar_write_backend_for_tests()
    if _restore_availability_clock is not None:
        _restore_availability_clock()
        _restore_availability_clock = None
    if _restore_calendar_approval_reset is not None:
        _restore_calendar_approval_reset()
        _restore_calendar_approval_reset = None
