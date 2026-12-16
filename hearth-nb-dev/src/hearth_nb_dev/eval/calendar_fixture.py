"""Hermetic calendar invites for shared eval cases (HEA-250)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, time as dt_time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from hearth_nb.calendar_read import (
    CalendarEvent,
    FakeCalendarBackend,
    reset_calendar_backend_for_tests,
    set_calendar_backend_for_tests,
)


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
    if not meta:
        return False
    wrote = _apply_calendar_write_fixture(meta)
    raw_events = meta.get("calendar_eval_events")
    if not raw_events:
        return wrote
    from hearth_nb.reminders.runtime import default_user_timezone

    tz = ZoneInfo(default_user_timezone())
    events = [_parse_event(item, tz=tz) for item in raw_events if isinstance(item, dict)]
    raw_perm = str(meta.get("calendar_eval_permission") or "granted")
    permission = raw_perm if raw_perm in {"granted", "denied", "unavailable"} else "granted"  # type: ignore[assignment]
    set_calendar_backend_for_tests(FakeCalendarBackend(events, permission=permission))
    return True


def _apply_calendar_write_fixture(meta: Mapping[str, Any]) -> bool:
    """Fake EventKit writes (HEA-97) so real-model evals never touch Calendar.app."""
    if not meta.get("calendar_eval_write"):
        return False
    from hearth_nb.calendar_write import (
        FakeCalendarWriteBackend,
        set_calendar_write_backend_for_tests,
    )

    set_calendar_write_backend_for_tests(FakeCalendarWriteBackend())
    return True


def clear_calendar_eval_fixture() -> None:
    from hearth_nb.calendar_write import reset_calendar_write_backend_for_tests

    reset_calendar_backend_for_tests()
    reset_calendar_write_backend_for_tests()