"""Build a short briefing from read-only sources in the schedule's timezone."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import NamedTuple, TypeVar

from hearth_nb import important_dates
from hearth_nb.connection_scopes import enabled as connection_scopes_enabled
from hearth_nb.calendar_read import CalendarQuery, list_events_for_query, nb_calendar_read_enabled
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.google.calendar_sanitize import scrub_forged_calendar_markers
from hearth_nb.mail.flags import nb_mail_read_enabled
from hearth_nb.reminders.runtime import SQLiteReminderStore, nb_reminders_enabled
from hearth_nb.reply_sanitize import sanitize_assistant_reply
from hearth_nb.secret_redaction import redact_reply
from hearth_nb.store.db import get_hearth_db

_LOG = logging.getLogger(__name__)
_ROWS_PER_SECTION = 4
_REPLY_CUE = re.compile(
    r"\?|\b(?:please (?:reply|respond|confirm|advise|review)|"
    r"(?:reply|response|confirmation|feedback|input|approval) (?:needed|required|requested)|"
    r"rsvp|action required)\b", re.IGNORECASE,
)
_AUTOMATED_SENDER = re.compile(
    r"\b(?:no[-_. ]?reply|do[-_. ]?not[-_. ]?reply|notifications?|newsletters?|mailer-daemon)\b", re.IGNORECASE,
)
_T = TypeVar("_T")


def _label(text: str, fallback: str = "") -> str:
    clean_line = " ".join(redact_reply(sanitize_assistant_reply(sanitize_document_text(text))).split())
    return (clean_line if len(clean_line) <= 96 else clean_line[:95] + "…") or fallback


def _read_source(name: str, read: Callable[[], _T | None]) -> _T | None:
    try:
        return read()
    except Exception:
        # Source exceptions can carry sensitive data. Log the source alone.
        _LOG.warning("Briefing source unavailable: %s", name)
        return None


async def _read_if_enabled(name: str, enabled: bool, read: Callable[[], _T | None]) -> _T | None:
    return await to_thread_with_context(_read_source, name, read) if enabled else None


class _Commitment(NamedTuple):
    instant: datetime | None  # UTC for comparisons across a local clock change
    line: str


def _clock(when: datetime) -> str:
    return when.strftime("%I:%M %p").lstrip("0")


def _calendar(start: datetime, end: datetime) -> tuple[list[_Commitment] | None, str | None]:
    from hearth_nb.google.api import list_google_calendar_events
    from hearth_nb.google.flags import nb_google_connect_enabled

    query = CalendarQuery(start, end, "today", free_check=False)
    apple = _read_source("Apple Calendar", lambda: list_events_for_query(query, include_google=False))
    google_on = not connection_scopes_enabled() and nb_google_connect_enabled()
    google = _read_source("Google Calendar", lambda: list_google_calendar_events(
        start=start, end=end, require_connection=True,
    )) if google_on else None
    apple_ok = apple is not None and apple.permission == "granted"
    google_events = google if isinstance(google, tuple) else None
    if not apple_ok and google_events is None:
        return None, "Apple Calendar, Google Calendar" if google_on else "Calendar"
    lines = []
    events = (apple.events if apple else ()) + (google_events or ())
    for event in sorted(events, key=lambda event: event.start_local):
        title = _label(scrub_forged_calendar_markers(event.title), "[event]")
        begins = event.start_local.astimezone(start.tzinfo)
        when = "Already started" if begins < start else _clock(begins)
        instant = None if event.all_day else begins.astimezone(timezone.utc)
        lines.append(_Commitment(instant, f"{'All day' if event.all_day else when} · {title}"))
    if google_on and google_events is None:
        return lines, "Google Calendar"
    return lines, None if apple_ok else "Apple Calendar"


def _reminders(store: SQLiteReminderStore | None, chat_id: str, start: datetime, end: datetime) -> list[_Commitment] | None:
    if store is None:
        return None
    start_utc, end_utc = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    due = []
    for row in store.list_pending():
        if row.chat_id != chat_id:
            continue
        when = datetime.fromisoformat(row.due_at_utc)
        when = when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)
        if start_utc <= when < end_utc:
            due.append((when, _label(row.text, "[item]")))
    return [
        _Commitment(when.astimezone(timezone.utc), f"{_clock(when.astimezone(start.tzinfo))} · {label}")
        for when, label in sorted(due)
    ]


def _mail() -> list[str] | None:
    from hearth_nb.mail.runtime import list_recent_mail
    from hearth_nb.mail.sanitize import scrub_forged_email_markers
    result = list_recent_mail(limit=30, since_hours=72)
    if result.permission != "granted":
        return None
    lines = []
    for row in sorted(result.messages, key=lambda row: row.date, reverse=True):
        # Use inbox headers only. Listing doesn't fetch bodies or mark mail read.
        sender = _label(scrub_forged_email_markers(row.sender), "Unknown sender")
        subject = _label(scrub_forged_email_markers(row.subject))
        if _REPLY_CUE.search(subject) and not _AUTOMATED_SENDER.search(row.sender):
            lines.append(f"{sender} · {subject}")
    return list(dict.fromkeys(lines))


def _add_section(lines: list[str], heading: str, items: list[str] | None) -> None:
    if items:
        lines.extend(("", heading, *(f"- {item}" for item in items[:_ROWS_PER_SECTION])))
        if len(items) > _ROWS_PER_SECTION:
            lines.append(f"- {len(items) - _ROWS_PER_SECTION} more")


def _timed_sections(lines: list[str], local: datetime, end: datetime, calendar: list[_Commitment] | None,
                    reminders: list[_Commitment] | None) -> None:
    now = local.astimezone(timezone.utc)
    end_utc = end.astimezone(timezone.utc)
    sections = (("Calendar today:", calendar or []), ("Reminders today:", reminders or []))
    upcoming = [
        (item.instant, section, index)
        for section, (_, items) in enumerate(sections)
        for index, item in enumerate(items)
        if item.instant is not None and now <= item.instant < end_utc
    ]
    # Break ties in display order. Keep the row in its section, counted once.
    first = min(upcoming, default=None)
    for section, (heading, items) in enumerate(sections):
        nearest = min((entry for entry in upcoming if entry[1] == section), default=None)
        display = [item.line for item in items]
        if nearest is not None:
            index = nearest[2]
            if nearest == first:
                display[index] = "Next: " + display[index]
            if index >= _ROWS_PER_SECTION:
                display.insert(_ROWS_PER_SECTION - 1, display.pop(index))
        _add_section(lines, heading, display)


async def compose_briefing(
    *,
    data_dir: Path,
    chat_id: str,
    local: datetime,
    reminder_store: Callable[[], SQLiteReminderStore | None],
) -> str:
    today = local.date()
    start = datetime.combine(today, time.min, tzinfo=local.tzinfo)
    end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=local.tzinfo)

    calendar_result, reminders, dates, mail = await asyncio.gather(
        _read_if_enabled("Calendar", nb_calendar_read_enabled(), lambda: _calendar(start, end)),
        _read_if_enabled("Reminders", nb_reminders_enabled(), lambda: _reminders(reminder_store(), chat_id, start, end)),
        _read_if_enabled("Important dates", important_dates.enabled(),
                         lambda: important_dates.list_upcoming_dates(get_hearth_db(data_dir), chat_id, today)),
        _read_if_enabled("Mail", nb_mail_read_enabled(), _mail),
    )
    calendar, calendar_skipped = calendar_result if calendar_result is not None else (None, "Calendar")
    lines = [f"Morning briefing — {local:%a %b %d, %Y}"]
    if not (calendar or reminders or any(when == today for when, _, _ in dates or [])):
        day_sources = (calendar, reminders, dates)
        if any(source is not None for source in day_sources):
            scope = " in the sources I could check" if calendar_skipped or None in day_sources else ""
            lines.extend(("", f"Your day looks clear{scope}."))
    _timed_sections(lines, local, end, calendar, reminders)
    _add_section(lines, "Upcoming important dates:", [
        f"{'Today' if when == today else when.strftime('%b %d')} · {_label(name, '[item]')} ({kind})"
        for when, name, kind in dates or []
    ])
    _add_section(lines, "Mail that may need a reply:", mail)
    skipped = [name for name in (
        calendar_skipped, "Reminders" if reminders is None else None,
        "Important dates" if dates is None else None, "Mail" if mail is None else None,
    ) if name]
    if skipped:
        lines.extend(("", f"Skipped (off or unavailable): {', '.join(skipped)}."))
    return "\n".join(lines)
