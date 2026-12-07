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
# HEA-247: "what's on" needs a calendar, day or time word, else it swallows named lists.
# Stdlib re: dateparser (BSD) search_dates is too fuzzy for intent routing.
_CUE = (
    r"(?:calendar|schedule|agenda|today|tonight|tomorrow|week|weekend|next\s+month|morning|afternoon|evening|"
    + "|".join(_WD)
    + r"|\d{1,2}(?::\d{2})?\s*[ap]\.?m|noon|\d{1,2}(?:st|nd|rd|th)|"
    r"(?:jan|feb|mar|apr|may|june?|july?|aug|sept?|oct|nov|dec|january|february|march|april|"
    r"august|september|october|november|december)\.?\s+\d{1,2})"
)
_READ = re.compile(rf"what(?:'s|s| is)\s+on\b.*?\b{_CUE}\b", re.I)
_AT_TIME = re.compile(
    r"\b(?:anything|meetings?|events?|appointments?)\s+at\s+(?:noon|\d{1,2}(?::\d{2})?\s*[ap]\.?m)\b", re.I
)
# "list of meetings" and "list my meetings today" are calendar reads with no extra cue.
# Same shape as hearth_nb.lists.runtime._RE_MEETING_LIST.
_MEETING_LIST = re.compile(
    r"\blist\s+(?:of\s+)?(?:my\s+)?(?:meetings|events|appointments)\b",
    re.I,
)
# "to-do" / "todo" / "to do". A hyphen is a word boundary, so "to" in "to-do" is not
# the preposition excluded below.
_TODO_LIST = re.compile(r"\bto[\s-]?do\s+list\b", re.I)
# Only a list that is the thing asked "on" (not "work on the guest list").
_ON_LIST = re.compile(
    r"\b(?:what(?:'s|s| is)|what\s+do\s+i\s+have|anything)\s+(?:(?:still|left|currently)\s+)?"
    r"on\s+(?:my|the|our|your|their|his|her|this|that|[\w-]+'s?)\s+"
    r"(?:(?!(?:for|about)\b)(?!to\b(?!-))[\w'-]+\s+){0,3}?list\b",
    re.I,
)
# Verbs the list detector also treats as a list action. "read" is omitted: the
# list matcher does not recognize it, so it must not block a calendar sentence.
_LIST_VERB = re.compile(r"\b(?:add|show|clear|empty|delete)\b.+\blist\b", re.I)
# Two characters before the period keep "p.m." in one piece.
_SENTENCE_END = re.compile(r"(?<=[?!;])\s+|(?<=[^.\s]{2}\.)\s+|\n")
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
    all_day: bool = False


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


def _calendar_sentences(text: str) -> list[str]:
    prepared = _prepare_calendar_text(text)
    parts = [s.strip() for s in _SENTENCE_END.split(prepared) if s.strip()]
    return parts or [prepared.strip()]


def _sentence_is_list_request(text: str) -> bool:
    """True when this sentence asks about a named list, not the calendar."""
    if _MEETING_LIST.search(text):
        return False
    if "calendar" in text.lower():
        return False
    if _ON_LIST.search(text):
        return True
    # A free-check in this same sentence stays a calendar question
    # ("am I free Friday to work on the guest list?").
    if _FREE.search(text):
        return False
    return bool(_LIST_VERB.search(text) or _TODO_LIST.search(text))


def _sentence_free_check_only(text: str) -> bool:
    """True when this sentence's only calendar signal is a free-time check."""
    if not _FREE.search(text):
        return False
    if _READ.search(text) or _AT_TIME.search(text) or _MEETING_LIST.search(text):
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
    low = text.lower()
    if _sentence_is_list_request(text):
        return False
    if any(p.search(text) for p in (_FREE, _READ, _AT_TIME, _MEETING_LIST)):
        return True
    if "tomorrow" in low and any(c in low for c in ("calendar", "what", "on my")):
        return True
    if "calendar" in low and any(c in low for c in ("today", "tomorrow", "mon", "tue", "wed", "thu", "fri", "sat", "sun")):
        return True
    return any(p in low for p in _PARTS) and any(w in low for w in _WD)


def _message_free_check(text: str) -> bool:
    """Free-time is per sentence. A list sentence does not inherit it from another."""
    sentences = _calendar_sentences(text)
    has_list = any(_sentence_is_list_request(s) for s in sentences)
    for sentence in sentences:
        if not _FREE.search(sentence):
            continue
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
                out.append(
                    CalendarEvent(
                        str(ek.title() or "(No title)"),
                        st.astimezone(start.tzinfo or timezone.utc),
                        en.astimezone(end.tzinfo or timezone.utc),
                        (str(ek.location() or "").strip() or None),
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
    for ev in result.events:
        title = sanitize_document_text(ev.title) or "[event]"
        when = "all day" if ev.all_day else (
            f"{ev.start_local.strftime('%I:%M %p').lstrip('0')} – "
            f"{ev.end_local.strftime('%I:%M %p').lstrip('0')}"
        )
        loc = f" @ {ev.location}" if ev.location else ""
        lines.append(f"- {title!r}: {when}{loc}")
    return "\n".join(lines)