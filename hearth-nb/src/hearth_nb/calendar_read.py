"""Read-only macOS Calendar for hearth-nb (HEA-51; EventKit via PyObjC MIT, stdlib parsing)."""

from __future__ import annotations

import logging
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

from hearth_nb.documents.sanitize import sanitize_document_text

logger = logging.getLogger(__name__)
PermissionState = Literal["granted", "denied", "unavailable"]
_WD = {
    "monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "tues": 1,
    "wednesday": 2, "wed": 2, "thursday": 3, "thu": 3, "thur": 3, "thurs": 3,
    "friday": 4, "fri": 4, "saturday": 5, "sat": 5, "sunday": 6, "sun": 6,
}
_PARTS = {"morning": (8, 12), "afternoon": (12, 17), "evening": (17, 21), "night": (21, 23)}
_FREE = re.compile(
    r"\bam\s+i\s+free\b|^\s*free\s+(?:on\s+)?(?:today|tonight|tomorrow|(?:mon|tues|wednes|thurs|fri|satur|sun)day)\b",
    re.I,
)
# HEA-247: "what's on" needs a calendar, agenda, day, or time word, else it swallows named lists.
# Stdlib re: dateparser (BSD) search_dates is too fuzzy for intent routing.
# Month names match with or without a day number ("December", "Dec 12", "Dec. 12").
_CUE = (
    r"(?:calendar|schedule|agenda|plate|standup|stand-?up|today|tonight|tomorrow|"
    r"week|weekend|weekly|month|day|morning|afternoon|evening|night|midnight|noon|now|later|"
    r"next\s+month|at\s+\d{1,2}(?::\d{2})?|"
    + "|".join(_WD)
    + r"|\d{1,2}(?::\d{2})?\s*[ap]\.?m|\d{1,2}(?:st|nd|rd|th)|"
    r"(?:jan|feb|mar|apr|may|june?|july?|aug|sept?|oct|nov|dec|january|february|march|april|"
    r"august|september|october|november|december)(?:\.?\s+\d{1,2})?)"
)
_READ = re.compile(rf"what(?:'s|s| is)\s+on\b.*?\b{_CUE}\b", re.I)
_WHATS_ON = re.compile(r"\bwhat(?:'s|s| is)\s+on\b", re.I)
_AGENDA = re.compile(rf"\b{_CUE}\b", re.I)
_AT_TIME = re.compile(
    r"\b(?:anything|meetings?|events?|appointments?)\s+at\s+(?:noon|\d{1,2}(?::\d{2})?\s*[ap]\.?m)\b", re.I
)
# Two characters before a period keep "p.m." intact. "Dr." / "Inc." are protected first.
_SENTENCE_END = re.compile(r"(?<=[?!;])\s+|(?<=[^.\s]{2}\.)\s+|\n")
_ABBREV_DOT = re.compile(
    r"\b(?:Mrs|Mr|Ms|Miss|Mx|Dr|Prof|Rev|St|Inc|Corp|Ltd|Co|Jr|Sr|vs|etc)\.",
    re.I,
)
# Title-case token + period before a following word (Capt. Reed, Ph. D., Lt. Gov.).
_CAPITAL_ABBREV_DOT = re.compile(r"\b(?:[A-Z][a-z]{1,4}|[A-Z]{1,2})\.(?=\s+[A-Za-z])")
# No. 5 / Apt. 4 — do not treat as a sentence end before the street or unit number.
_NUMBERED_ABBREV_DOT = re.compile(r"\b(?:No|Apt|Rm|Ste|Bldg)\.(?=\s*\d)|#(?=\s*\d)", re.I)
_ABBREV_MARK = "\x00"
# "Dec. 12" is a date, not a sentence end.
_MONTH_DOT = re.compile(r"\b(jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\.(?=\s*\d)", re.I)
CALENDAR_READ_TOOL_NAMES = frozenset({"list_calendar_events"})
_MSG_DENIED = (
    "Calendar access isn't granted yet. Open System Settings → Privacy & Security → "
    "Calendars and allow Hearth, then ask again."
)


@dataclass(frozen=True)
class CalendarQuery:
    start_local: datetime
    end_local: datetime
    label: str
    free_check: bool


@dataclass(frozen=True)
class CalendarEvent:
    title: str
    start_local: datetime
    end_local: datetime
    location: str | None = None
    notes: str | None = None
    organizer: str | None = None
    attendees: tuple[str, ...] = ()
    url: str | None = None
    all_day: bool = False


def _sanitize_calendar_field(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = sanitize_document_text(text)
    return cleaned or None


def _sanitize_calendar_fields(event: CalendarEvent) -> CalendarEvent:
    attendees = tuple(
        part
        for raw in event.attendees
        if (part := _sanitize_calendar_field(raw))
    )
    return CalendarEvent(
        title=_sanitize_calendar_field(event.title) or "[event]",
        start_local=event.start_local,
        end_local=event.end_local,
        location=_sanitize_calendar_field(event.location),
        notes=_sanitize_calendar_field(event.notes),
        organizer=_sanitize_calendar_field(event.organizer),
        attendees=attendees,
        url=_sanitize_calendar_field(event.url),
        all_day=event.all_day,
    )


@dataclass(frozen=True)
class CalendarListResult:
    events: tuple[CalendarEvent, ...]
    permission: PermissionState
    detail: str | None = None


def nb_calendar_read_enabled() -> bool:
    v = (os.environ.get("HEARTH_NB_CALENDAR_READ_ENABLED") or "").strip().lower()
    return v in {"1", "true", "yes", "on"}


def _prepare_calendar_text(text: str) -> str:
    return _MONTH_DOT.sub(r"\1", text.replace("’", "'"))


def user_message_whats_on_calendar(text: str) -> bool:
    """True when "what's on ..." names the calendar or agenda, not a list.

    Groceries or shopping elsewhere in the sentence do not veto agenda reads
    ("what's on today before shopping"). Only vetoes when the list is the
    object of "on" (see lists.runtime.user_message_whats_on_list_object).
    """
    from hearth_nb.lists.runtime import (
        user_message_on_named_list,
        user_message_whats_on_list_object,
    )

    if not _WHATS_ON.search(text) or not _AGENDA.search(text):
        return False
    if user_message_on_named_list(text) or user_message_whats_on_list_object(text):
        return False
    return True


def message_clauses(text: str) -> list[str]:
    """Split on sentence ends for per-clause list/calendar routing."""
    return _calendar_sentences(text)


def _protect_abbrev_periods(text: str) -> str:
    def _mark(match: re.Match[str]) -> str:
        return match.group(0)[:-1] + _ABBREV_MARK

    text = _ABBREV_DOT.sub(_mark, text)
    text = _NUMBERED_ABBREV_DOT.sub(_mark, text)
    return _CAPITAL_ABBREV_DOT.sub(_mark, text)


def _calendar_sentences(text: str) -> list[str]:
    prepared = _protect_abbrev_periods(_prepare_calendar_text(text))
    parts: list[str] = []
    for raw in _SENTENCE_END.split(prepared):
        sentence = raw.replace(_ABBREV_MARK, ".").strip()
        if sentence:
            parts.append(sentence)
    if parts:
        return parts
    return [prepared.replace(_ABBREV_MARK, ".").strip()]


def _sentence_is_list_request(text: str) -> bool:
    """True when this sentence is a list action, same predicate as the list router."""
    from hearth_nb.lists.runtime import user_message_requests_list_action

    return user_message_requests_list_action(text)


def _sentence_free_check_only(text: str) -> bool:
    """True when this sentence's only calendar signal is a free-time check."""
    from hearth_nb.lists.runtime import user_message_requests_meeting_list

    if not _FREE.search(text):
        return False
    if _READ.search(text) or _AT_TIME.search(text) or user_message_requests_meeting_list(text):
        return False
    return "calendar" not in text.lower()


def user_message_requests_calendar_read(text: str) -> bool:
    sentences = _calendar_sentences(text)
    has_list = any(_sentence_is_list_request(s) for s in sentences)
    for sentence in sentences:
        # A list sentence must not pick up "am I free" from a neighbor.
        if has_list and _sentence_free_check_only(sentence):
            continue
        if _sentence_requests_calendar_read(sentence):
            return True
    return False


def _sentence_requests_calendar_read(text: str) -> bool:
    from hearth_nb.lists.runtime import user_message_requests_meeting_list

    low = text.lower()
    if _sentence_is_list_request(text):
        return False
    calendar_hit = any(p.search(text) for p in (_FREE, _READ, _AT_TIME))
    if calendar_hit or user_message_requests_meeting_list(text):
        return True
    if "tomorrow" in low and any(c in low for c in ("calendar", "what", "on my")):
        return True
    if "calendar" in low and any(c in low for c in ("today", "tomorrow", "mon", "tue", "wed", "thu", "fri", "sat", "sun")):
        return True
    return any(p in low for p in _PARTS) and any(w in low for w in _WD)


def _message_free_check(text: str) -> bool:
    """Free-time is per sentence. Comma-joined list+free in one sentence counts."""
    from hearth_nb.lists.runtime import user_message_requests_list_action

    sentences = _calendar_sentences(text)
    has_list = any(_sentence_is_list_request(s) for s in sentences)
    for sentence in sentences:
        if not _FREE.search(sentence):
            continue
        if user_message_requests_list_action(sentence):
            return True
        if _sentence_is_list_request(sentence):
            continue
        if has_list and _sentence_free_check_only(sentence):
            continue
        return True
    return False


def parse_calendar_query(
    text: str, *, tz_name: str, reference_utc: datetime | None = None
) -> CalendarQuery:
    tz = ZoneInfo(tz_name)
    ref = (reference_utc or datetime.now(tz=tz)).astimezone(tz)
    low = text.lower().replace("’", "'")
    start_h, end_h, part_lbl = 0, 24, ""
    for part, (lo, hi) in _PARTS.items():
        if part in low:
            start_h, end_h, part_lbl = lo, hi, f" {part}"
            break
    day, lbl = None, ""
    if "tomorrow" in low:
        day, lbl = (ref + timedelta(days=1)).date(), "tomorrow"
    elif "today" in low:
        day, lbl = ref.date(), "today"
    else:
        for name in _WD:
            if re.search(rf"\b{re.escape(name)}\b", low):
                day = ref.date() + timedelta(days=(_WD[name] - ref.weekday()) % 7)
                lbl = name
                break
    if day is None:
        day = (ref + timedelta(days=1)).date() if _READ.search(low) else ref.date()
        lbl = "tomorrow" if day != ref.date() else "today"
    start = datetime.combine(day, dt_time(start_h), tzinfo=tz)
    end = (
        datetime.combine(day, dt_time(23, 59, 59), tzinfo=tz)
        if end_h >= 24
        else datetime.combine(day, dt_time(end_h), tzinfo=tz)
    )
    return CalendarQuery(start, end, f"{lbl or day.strftime('%A')}{part_lbl}".strip(), _message_free_check(text))


class CalendarReadBackend(Protocol):
    def list_events(self, *, start: datetime, end: datetime) -> CalendarListResult: ...


class FakeCalendarBackend:
    def __init__(self, events: list[CalendarEvent] | None = None, *, permission: PermissionState = "granted") -> None:
        self._events = tuple(events or [])
        self.permission = permission

    def list_events(self, *, start: datetime, end: datetime) -> CalendarListResult:
        if self.permission != "granted":
            return CalendarListResult((), self.permission, _MSG_DENIED)
        hits = [e for e in self._events if e.start_local < end and e.end_local > start]
        return CalendarListResult(tuple(sorted(hits, key=lambda e: e.start_local)), "granted")


class EventKitCalendarBackend:
    def list_events(self, *, start: datetime, end: datetime) -> CalendarListResult:
        if sys.platform != "darwin":
            return CalendarListResult((), "unavailable", "Calendar read requires macOS.")
        try:
            import EventKit  # type: ignore[import-not-found]
            from Foundation import NSDate  # type: ignore[import-not-found]
        except ImportError:
            return CalendarListResult(
                (), "unavailable", "EventKit bindings missing (pyobjc-framework-EventKit, MIT)."
            )
        try:
            store = EventKit.EKEventStore.alloc().init()
            if int(EventKit.EKEventStore.authorizationStatusForEntityType_(0)) not in {3, 4}:
                return CalendarListResult((), "denied", _MSG_DENIED)
            pred = store.predicateForEventsWithStartDate_endDate_calendars_(
                NSDate.dateWithTimeIntervalSince1970_(start.timestamp()),
                NSDate.dateWithTimeIntervalSince1970_(end.timestamp()),
                None,
            )
            out: list[CalendarEvent] = []
            for ek in store.eventsMatchingPredicate_(pred) or []:
                st = datetime.fromtimestamp(float(ek.startDate().timeIntervalSince1970()), tz=timezone.utc)
                en = datetime.fromtimestamp(float(ek.endDate().timeIntervalSince1970()), tz=timezone.utc)
                org_name: str | None = None
                organizer = ek.organizer()
                if organizer is not None:
                    org_name = str(organizer.name() or "").strip() or None
                attendee_names: list[str] = []
                for person in ek.attendees() or []:
                    label = str(person.name() or "").strip()
                    if label:
                        attendee_names.append(label)
                event_url: str | None = None
                if ek.URL() is not None:
                    event_url = str(ek.URL().absoluteString() or "").strip() or None
                out.append(
                    CalendarEvent(
                        str(ek.title() or "(No title)"),
                        st.astimezone(start.tzinfo or timezone.utc),
                        en.astimezone(end.tzinfo or timezone.utc),
                        (str(ek.location() or "").strip() or None),
                        (str(ek.notes() or "").strip() or None),
                        org_name,
                        tuple(attendee_names),
                        event_url,
                        bool(ek.isAllDay()),
                    )
                )
            return CalendarListResult(tuple(sorted(out, key=lambda e: e.start_local)), "granted")
        except Exception:
            logger.exception("EventKit read failed")
            return CalendarListResult((), "unavailable", "I couldn't read Calendar just now.")

_TEST_BACKEND: CalendarReadBackend | None = None


def set_calendar_backend_for_tests(backend: CalendarReadBackend | None) -> None:
    global _TEST_BACKEND
    _TEST_BACKEND = backend


def reset_calendar_backend_for_tests() -> None:
    set_calendar_backend_for_tests(None)


def list_events_for_query(query: CalendarQuery) -> CalendarListResult:
    backend: CalendarReadBackend = _TEST_BACKEND or EventKitCalendarBackend()
    return backend.list_events(start=query.start_local, end=query.end_local)


def format_calendar_reply(query: CalendarQuery, result: CalendarListResult) -> str:
    if result.permission == "denied":
        return result.detail or _MSG_DENIED
    if result.permission == "unavailable":
        return result.detail or "I can't read Calendar on this machine."
    window = query.label or "that time"
    if not result.events:
        return (
            f"You look free {window} (no events on your calendar)."
            if query.free_check
            else f"No events on your calendar for {window}."
        )
    head = (
        f"You're not fully free {window} — {len(result.events)} event(s):"
        if query.free_check
        else f"{len(result.events)} event(s) for {window}:"
    )
    lines = [head]
    for raw in result.events:
        ev = _sanitize_calendar_fields(raw)
        when = "all day" if ev.all_day else (
            f"{ev.start_local.strftime('%I:%M %p').lstrip('0')} – "
            f"{ev.end_local.strftime('%I:%M %p').lstrip('0')}"
        )
        loc = f" @ {ev.location}" if ev.location else ""
        lines.append(f"- {ev.title!r}: {when}{loc}")
        for label, value in (
            ("notes", ev.notes),
            ("organizer", ev.organizer),
            ("url", ev.url),
        ):
            if value:
                lines.append(f"  {label}: {value}")
        if ev.attendees:
            lines.append(f"  attendees: {', '.join(ev.attendees)}")
    return "\n".join(lines)