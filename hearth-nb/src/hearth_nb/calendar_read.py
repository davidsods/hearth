"""Read-only macOS Calendar for hearth-nb (HEA-51; EventKit via PyObjC MIT, stdlib parsing)."""

from __future__ import annotations

import logging
import os
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta, timezone
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

from hearth_nb import connection_scopes
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.secret_redaction import redact_reply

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
_MSG_GOOGLE_ONLY = (
    "This is only your Google Calendar, so you may have other events. To include your Mac calendar, open System Settings → "
    "Privacy & Security → Calendars and allow Hearth."
)
_MAC_FAILED = "I couldn't read your Mac calendar just now."
_MAC_CONNECT = "Choose a Mac calendar in Connections, then ask again."
_GOOGLE_FAILED = "I couldn't read your Google Calendar just now."
CALENDAR_DAY_UNRESOLVED_MSG = "which day do you mean?"
_MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9, "october": 10, "oct": 10,
    "november": 11, "nov": 11, "december": 12, "dec": 12,
}
_MONTH_NAMES = (
    "",
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
_RE_NAMED_MONTH_DAY = re.compile(
    r"\b("
    + "|".join(sorted(_MONTHS.keys(), key=len, reverse=True))
    + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b",
    re.I,
)
_RE_SLASH_DATE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")
_RE_THE_ORDINAL = re.compile(r"\bthe\s+(\d{1,2})(?:st|nd|rd|th)\b", re.I)
_RE_NEXT_MONTH = re.compile(r"\bnext\s+month\b", re.I)
_RE_NEXT_WEEK = re.compile(r"\bnext\s+week\b", re.I)
_RE_THIS_WEEK = re.compile(r"\bthis\s+week\b", re.I)
_RE_CLOCK_AT = re.compile(
    r"\bat\s+(?:noon|midnight|(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?)\b", re.I
)
_RE_CLOCK_BARE = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?\b", re.I)


@dataclass(frozen=True)
class CalendarQuery:
    start_local: datetime
    end_local: datetime
    label: str
    free_check: bool
    resolved: bool = True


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
    busy: bool = True
    declined: bool = False  # by the user


def _sanitize_calendar_field(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = sanitize_document_text(text)
    return cleaned or None


def _calendar_field_visible_in_reply(text: str | None) -> str | None:
    """Omit fenced Google Calendar fields from short list replies (HEA-258)."""
    if not text or "HEARTH_UNTRUSTED_CALENDAR_START" in text:
        return None
    return _sanitize_calendar_field(text)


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
        busy=event.busy,
        declined=event.declined,
    )


@dataclass(frozen=True)
class CalendarListResult:
    events: tuple[CalendarEvent, ...]
    permission: PermissionState
    detail: str | None = None  # with "granted": which connected calendar is missing from the events


def nb_calendar_read_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value("HEARTH_NB_CALENDAR_READ_ENABLED")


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


def _expand_year(raw: str | None, *, default: int) -> int:
    if raw is None:
        return default
    year = int(raw)
    return 2000 + year if year < 100 else year


def _next_calendar_date(month: int, day: int, ref: date) -> date | None:
    for year in (ref.year, ref.year + 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            return None
        if candidate >= ref:
            return candidate
    return None


def _date_label(day: date) -> str:
    return f"{_MONTH_NAMES[day.month]} {day.day}"


def _parse_named_month_day(low: str, ref: date) -> date | None:
    match = _RE_NAMED_MONTH_DAY.search(low)
    if match is None:
        return None
    month = _MONTHS[match.group(1).lower()]
    return _next_calendar_date(month, int(match.group(2)), ref)


def _parse_slash_date(low: str, ref: date) -> date | None:
    """Parse ``M/D`` or ``M/D/YY`` as US month/day (not day/month)."""
    match = _RE_SLASH_DATE.search(low)
    if match is None:
        return None
    month, day = int(match.group(1)), int(match.group(2))
    year = _expand_year(match.group(3), default=ref.year)
    try:
        candidate = date(year, month, day)
    except ValueError:
        return None
    if match.group(3) is None and candidate < ref:
        try:
            candidate = date(ref.year + 1, month, day)
        except ValueError:
            return None
    return candidate


def _parse_ordinal_day(low: str, ref: date) -> date | None:
    if _RE_NAMED_MONTH_DAY.search(low):
        return None
    match = _RE_THE_ORDINAL.search(low)
    if match is None:
        return None
    day_num = int(match.group(1))
    if not 1 <= day_num <= 31:
        return None
    try:
        candidate = date(ref.year, ref.month, day_num)
    except ValueError:
        return None
    if candidate < ref:
        next_month = ref.month + 1
        next_year = ref.year
        if next_month > 12:
            next_month, next_year = 1, ref.year + 1
        try:
            candidate = date(next_year, next_month, day_num)
        except ValueError:
            return None
    return candidate


def _this_week_range(ref: date) -> tuple[date, date]:
    """Inclusive range from *ref* through the Sunday ending the current ISO week."""
    sunday = ref + timedelta(days=(6 - ref.weekday()) % 7)
    return ref, sunday


def _next_week_range(ref: date) -> tuple[date, date]:
    this_monday = ref - timedelta(days=ref.weekday())
    next_monday = this_monday + timedelta(days=7)
    return next_monday, next_monday + timedelta(days=6)


def _next_month_range(ref: date) -> tuple[date, date]:
    if ref.month == 12:
        start = date(ref.year + 1, 1, 1)
    else:
        start = date(ref.year, ref.month + 1, 1)
    if start.month == 12:
        end = date(start.year, 12, 31)
    else:
        end = date(start.year, start.month + 1, 1) - timedelta(days=1)
    return start, end


def _parse_clock_window(low: str) -> tuple[int, int, str] | None:
    """Return local start hour, minute, and label for a clock-time phrase."""
    if re.search(r"\b(?:at\s+)?noon\b", low):
        return 12, 0, "at noon"
    if re.search(r"\b(?:at\s+)?midnight\b", low):
        return 0, 0, "at midnight"
    match = _RE_CLOCK_AT.search(low) or _RE_CLOCK_BARE.search(low)
    if match is None:
        return None
    hour12 = int(match.group(1))
    minute = int(match.group(2) or 0)
    meridian = match.group(3).lower()
    hour24 = hour12 % 12 + (12 if meridian == "p" else 0)
    clock_lbl = f"at {hour12}{'' if minute == 0 else f':{minute:02d}'}{meridian}m"
    return hour24, minute, clock_lbl


def _unresolved_query(ref: datetime, tz: ZoneInfo, text: str) -> CalendarQuery:
    return CalendarQuery(
        ref,
        ref,
        "",
        _message_free_check(text),
        resolved=False,
    )


def parse_calendar_query(
    text: str, *, tz_name: str, reference_utc: datetime | None = None
) -> CalendarQuery:
    tz = ZoneInfo(tz_name)
    ref = (reference_utc or datetime.now(tz=tz)).astimezone(tz)
    low = _prepare_calendar_text(text).lower()
    start_h, end_h, part_lbl = 0, 24, ""
    for part, (lo, hi) in _PARTS.items():
        if part in low:
            start_h, end_h, part_lbl = lo, hi, f" {part}"
            break
    clock = _parse_clock_window(low)
    clock_start_min = 0
    if clock is not None:
        start_h, clock_start_min, clock_lbl = clock
        part_lbl = ""
    else:
        clock_lbl = ""
    range_start: date | None = None
    range_end: date | None = None
    day: date | None = None
    lbl = ""
    if _RE_NEXT_MONTH.search(low):
        range_start, range_end = _next_month_range(ref.date())
        lbl = "next month"
    elif _RE_NEXT_WEEK.search(low):
        range_start, range_end = _next_week_range(ref.date())
        lbl = "next week"
    elif _RE_THIS_WEEK.search(low):
        range_start, range_end = _this_week_range(ref.date())
        lbl = "this week"
    elif "tomorrow" in low:
        day, lbl = (ref + timedelta(days=1)).date(), "tomorrow"
    elif "today" in low or "tonight" in low:
        day, lbl = ref.date(), "today"
    else:
        for name in _WD:
            if re.search(rf"\b{re.escape(name)}\b", low):
                day = ref.date() + timedelta(days=(_WD[name] - ref.weekday()) % 7)
                lbl = name
                break
    if day is None and range_start is None:
        for parser in (_parse_named_month_day, _parse_slash_date, _parse_ordinal_day):
            day = parser(low, ref.date())
            if day is not None:
                lbl = _date_label(day)
                break
    if day is None and range_start is None and clock is not None:
        day, lbl = ref.date(), "today"
    if day is None and range_start is None:
        if _READ.search(low):
            return _unresolved_query(ref, tz, text)
        day, lbl = ref.date(), "today"
    if range_start is not None and range_end is not None:
        start = datetime.combine(range_start, dt_time(0), tzinfo=tz)
        end = datetime.combine(range_end, dt_time(23, 59, 59), tzinfo=tz)
    else:
        assert day is not None
        start = datetime.combine(day, dt_time(start_h, clock_start_min), tzinfo=tz)
        if clock is not None:
            end = start + timedelta(hours=1)
        elif end_h >= 24:
            end = datetime.combine(day, dt_time(23, 59, 59), tzinfo=tz)
        else:
            end = datetime.combine(day, dt_time(end_h), tzinfo=tz)
    label = " ".join(p for p in (lbl, clock_lbl, part_lbl.strip()) if p).strip()
    if not label and day is not None:
        label = day.strftime("%A")
    return CalendarQuery(start, end, label, _message_free_check(text))


class CalendarReadBackend(Protocol):
    def list_events(self, *, start: datetime, end: datetime) -> CalendarListResult: ...


def _calendar_denied_copy() -> str:
    from hearth_nb.permission_check.messages import tool_denied_message

    return tool_denied_message("calendars", legacy=_MSG_DENIED)


class FakeCalendarBackend:
    def __init__(self, events: list[CalendarEvent] | None = None, *, permission: PermissionState = "granted") -> None:
        self._events = tuple(events or [])
        self.permission = permission

    def list_events(self, *, start: datetime, end: datetime) -> CalendarListResult:
        if self.permission != "granted":
            return CalendarListResult((), self.permission, _calendar_denied_copy())
        hits = [e for e in self._events if e.start_local < end and e.end_local > start]
        return CalendarListResult(tuple(sorted(hits, key=lambda e: e.start_local)), "granted")


class EventKitCalendarBackend:
    def list_events(self, *, start: datetime, end: datetime, limit: int | None = None) -> CalendarListResult:
        if sys.platform != "darwin":
            return CalendarListResult((), "unavailable", "Calendar read requires macOS.")
        scope = connection_scopes.calendar_read_scope()
        if scope is None:
            return CalendarListResult((), "denied", connection_scopes.denied(_MAC_CONNECT))
        try:
            import EventKit  # type: ignore[import-not-found]
            from Foundation import NSDate  # type: ignore[import-not-found]
        except ImportError:
            return CalendarListResult(
                (), "unavailable", "EventKit bindings missing (pyobjc-framework-EventKit, MIT)."
            )
        try:
            # EventKit assigns 3 to full access (formerly authorized) and 4 to write-only access.
            if int(EventKit.EKEventStore.authorizationStatusForEntityType_(0)) != 3:
                return CalendarListResult((), "denied", connection_scopes.denied(_calendar_denied_copy()))
            store = EventKit.EKEventStore.alloc().init()
            calendars = None  # EventKit searches all calendars when given nil.
            if scope is not True:
                calendar = store.calendarWithIdentifier_(scope)
                if calendar is None:
                    return CalendarListResult((), "denied", connection_scopes.denied(_MAC_CONNECT))
                calendars = [calendar]
            pred = store.predicateForEventsWithStartDate_endDate_calendars_(
                NSDate.dateWithTimeIntervalSince1970_(start.timestamp()),
                NSDate.dateWithTimeIntervalSince1970_(end.timestamp()),
                calendars,
            )
            out: list[CalendarEvent] = []
            for ek in (store.eventsMatchingPredicate_(pred) or [])[-limit if limit else None:]:
                st = datetime.fromtimestamp(float(ek.startDate().timeIntervalSince1970()), tz=timezone.utc)
                en = datetime.fromtimestamp(float(ek.endDate().timeIntervalSince1970()), tz=timezone.utc)
                org_name: str | None = None
                organizer = ek.organizer()
                if organizer is not None:
                    org_name = str(organizer.name() or "").strip() or None
                attendee_names: list[str] = []
                declined = False
                for person in ek.attendees() or []:
                    if person.isCurrentUser() and int(person.participantStatus()) == 3:  # EKParticipantStatusDeclined
                        declined = True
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
                        busy=ek.availability() != EventKit.EKEventAvailabilityFree,
                        declined=declined,
                    )
                )
            return CalendarListResult(tuple(sorted(out, key=lambda e: e.start_local)), "granted")
        except Exception:
            logger.exception("EventKit read failed")
            return CalendarListResult((), "unavailable", _MAC_FAILED)

_TEST_BACKEND: CalendarReadBackend | None = None


def set_calendar_backend_for_tests(backend: CalendarReadBackend | None) -> None:
    global _TEST_BACKEND
    _TEST_BACKEND = backend


def reset_calendar_backend_for_tests() -> None:
    set_calendar_backend_for_tests(None)


def list_events_for_query(
    query: CalendarQuery, *, require_complete: bool = False, include_google: bool = True,
) -> CalendarListResult:
    backend: CalendarReadBackend = _TEST_BACKEND or EventKitCalendarBackend()
    result = backend.list_events(start=query.start_local, end=query.end_local)
    if connection_scopes.enabled() or not include_google or (require_complete and result.permission != "granted"):
        return result
    connected = True  # until known, a failure is reported rather than hidden
    try:
        from hearth_nb.google.api import list_google_calendar_events
        from hearth_nb.google.flags import nb_google_connect_enabled
        from hearth_nb.google.oauth_flow import is_google_connected

        if not nb_google_connect_enabled():
            return result
        # Asked first: a failed refresh can sign the user out.
        connected = is_google_connected()
        if require_complete and not connected:
            return result
        kwargs = {"busy_only": True} if require_complete else {}
        extra = list_google_calendar_events(start=query.start_local, end=query.end_local, **kwargs)
    except Exception as exc:  # noqa: BLE001 — the other calendar can still be shown
        logger.warning("google calendar not read: %s", type(exc).__name__)
        extra = _GOOGLE_FAILED
    if isinstance(extra, str):
        return _without_google(result, extra, require_complete) if connected else result
    if not extra:
        return result
    merged = tuple(sorted(result.events + extra, key=lambda e: e.start_local))
    if result.permission == "granted":
        return CalendarListResult(merged, "granted", result.detail)
    detail = None  # a machine with no Mac calendar isn't missing one
    if result.detail == _MAC_CONNECT:
        detail = f"This is only your Google Calendar. {_MAC_CONNECT}"
    elif result.permission == "denied":
        detail = _MSG_GOOGLE_ONLY
    elif result.detail == _MAC_FAILED:
        detail = f"This is only your Google Calendar, so you may have other events. {_MAC_FAILED}"
    return CalendarListResult(merged, "granted", detail)


def _without_google(result: CalendarListResult, why: str, require_complete: bool) -> CalendarListResult:
    """The Mac calendar's events, saying Google's are missing. With no events, or when half isn't enough, only why."""
    if result.permission != "granted":
        return CalendarListResult((), result.permission, " ".join(filter(None, (result.detail, why))))
    if require_complete:
        return CalendarListResult((), "unavailable", why)
    if not result.events:
        return CalendarListResult((), "unavailable", f"{why} Your Mac calendar has nothing then, but I can't say that you're free.")
    return CalendarListResult(result.events, "granted", f"This is only your Mac calendar, so you may have other events. {why}")


def format_calendar_reply(query: CalendarQuery, result: CalendarListResult) -> str:
    if result.permission == "denied":
        return redact_reply(result.detail or _calendar_denied_copy())
    if result.permission == "unavailable":
        return redact_reply(result.detail or "I can't read Calendar on this machine.")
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
        loc_value = _calendar_field_visible_in_reply(ev.location)
        loc = f" @ {loc_value}" if loc_value else ""
        lines.append(f"- {ev.title!r}: {when}{loc}")
        for label, value in (
            ("notes", _calendar_field_visible_in_reply(ev.notes)),
            ("organizer", _calendar_field_visible_in_reply(ev.organizer)),
            ("url", _calendar_field_visible_in_reply(ev.url)),
        ):
            if value:
                lines.append(f"  {label}: {value}")
        if ev.attendees:
            lines.append(f"  attendees: {', '.join(ev.attendees)}")
    if result.detail:
        lines.append(result.detail)
    return "\n".join(lines)
