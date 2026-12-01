"""Calendar adapter — EventKit-oriented stubs; writes gated when they notify others."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from hearth_daemon.tools.platform import is_macos

logger = logging.getLogger(__name__)

_CALENDAR_STUB_LOG: list[dict[str, Any]] = []


def reset_calendar_stub_log() -> None:
    _CALENDAR_STUB_LOG.clear()


def calendar_stub_log() -> list[dict[str, Any]]:
    return list(_CALENDAR_STUB_LOG)


@dataclass(frozen=True)
class CalendarEvent:
    title: str
    start: str
    end: str
    location: str | None


def list_upcoming_events(*, days_ahead: int = 7, limit: int = 10) -> list[CalendarEvent]:
    """List upcoming events. Stub until EventKit bridge; documents macOS Calendar permission."""
    days_ahead = max(1, min(days_ahead, 30))
    limit = max(1, min(limit, 25))
    if not is_macos():
        logger.info("calendar list stub (non-macOS) days=%s", days_ahead)
        return [
            CalendarEvent(
                title="[stub] Sample event",
                start=datetime.now().replace(hour=9, minute=0, second=0, microsecond=0).isoformat(),
                end=datetime.now().replace(hour=10, minute=0, second=0, microsecond=0).isoformat(),
                location=None,
            )
        ]
    logger.info("calendar list stub (macOS) days=%s limit=%s", days_ahead, limit)
    return [
        CalendarEvent(
            title=f"[stub] Next {days_ahead} day(s)",
            start="—",
            end="—",
            location="Enable Calendar access in System Settings via Hearth.app (M5+).",
        )
    ]


def format_events(events: list[CalendarEvent]) -> str:
    if not events:
        return "No upcoming events."
    lines = []
    for ev in events:
        loc = f" @ {ev.location}" if ev.location else ""
        lines.append(f"- {ev.title}: {ev.start} → {ev.end}{loc}")
    return f"{len(events)} event(s):\n" + "\n".join(lines)


def execute_calendar_create(payload: dict[str, Any]) -> str:
    title = str(payload.get("title", "")).strip()
    start = str(payload.get("start_iso", "")).strip()
    end = str(payload.get("end_iso", "")).strip()
    attendees = payload.get("attendees") or []
    if not title or not start or not end:
        raise ValueError("calendar create requires title, start_iso, end_iso")
    record = {
        "title": title,
        "start_iso": start,
        "end_iso": end,
        "attendees": list(attendees),
    }
    _CALENDAR_STUB_LOG.append(record)
    logger.info("Calendar stub create %r attendees=%s", title, len(attendees))
    extra = ""
    if attendees:
        extra = " Invites would be sent after Calendar permission is granted."
    return f"Created calendar event {title!r} ({start} – {end}) [stub].{extra}"