"""Calendar create/move via EventKit (HEA-97). Read paths stay in calendar_read."""

from __future__ import annotations

import logging
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

from hearth_nb.calendar_read import (
    CALENDAR_DAY_UNRESOLVED_MSG,
    CalendarEvent,
    _MONTHS,
    _RE_CLOCK_AT,
    _RE_CLOCK_BARE,
    _RE_NAMED_MONTH_DAY,
    _RE_NEXT_WEEK,
    _RE_SLASH_DATE,
    _RE_THE_ORDINAL,
    _WD,
    _prepare_calendar_text,
    _sanitize_calendar_field,
)
from hearth_nb.calendar_write_idempotency import (
    CalendarWriteIdempotency,
    begin_calendar_write,
    complete_calendar_write,
)
from hearth_nb.flags import flag_env_value

logger = logging.getLogger(__name__)

HEARTH_NB_CALENDAR_WRITE_ENABLED = "HEARTH_NB_CALENDAR_WRITE_ENABLED"

_MSG_DENIED = (
    "Calendar write access isn't granted yet. Open System Settings → Privacy & Security → "
    "Calendars and allow Hearth, then ask again."
)
_MSG_UNAVAILABLE = "I can't change Calendar on this machine."
_CLARIFY_TIME = "What time should it start?"
_CLARIFY_DAY = CALENDAR_DAY_UNRESOLVED_MSG


class CalendarWriteValidationError(Exception):
    def __init__(self, user_message: str) -> None:
        super().__init__(user_message)
        self.user_message = user_message


class CalendarWriteClarify(Exception):
    def __init__(self, question: str) -> None:
        super().__init__(question)
        self.question = question


@dataclass(frozen=True)
class CalendarWriteRequest:
    title: str
    start: datetime
    end: datetime
    calendar: str | None = None
    location: str | None = None
    notes: str | None = None


@dataclass(frozen=True)
class CalendarWriteOutcome:
    ok: bool
    message: str
    event_id: str | None = None


@dataclass(frozen=True)
class ParsedSchedulePhrase:
    title: str
    start: datetime
    end: datetime
    location: str | None = None


class CalendarWriteBackend(Protocol):
    def create_event(self, request: CalendarWriteRequest) -> CalendarWriteOutcome: ...

    def update_event(
        self, event_id: str, request: CalendarWriteRequest
    ) -> CalendarWriteOutcome: ...


def nb_calendar_write_enabled() -> bool:
    return flag_env_value(HEARTH_NB_CALENDAR_WRITE_ENABLED)


def _default_tz(tz_name: str | None) -> ZoneInfo:
    if tz_name:
        try:
            return ZoneInfo(tz_name)
        except Exception:
            pass
    return ZoneInfo("UTC")


def _parse_iso_local(value: str, *, tz: ZoneInfo) -> datetime:
    raw = str(value or "").strip()
    if not raw:
        raise CalendarWriteValidationError("Start and end times are required.")
    try:
        if raw.endswith("Z"):
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        else:
            dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise CalendarWriteValidationError("I couldn't read that date or time.") from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def _needs_time_clarify(start: datetime, *, all_day: bool = False) -> bool:
    if all_day:
        return False
    return start.hour == 0 and start.minute == 0 and start.second == 0


def _friday_midnight_edge(reference: datetime, start: datetime) -> bool:
    """Near week boundary: 'next Friday' without time at midnight on Friday."""
    ref = reference.astimezone(start.tzinfo)
    if start.weekday() != 4:
        return False
    if not _needs_time_clarify(start):
        return False
    days = (start.date() - ref.date()).days
    return 1 <= days <= 8


def validate_create_request(
    *,
    title: str = "",
    start: str = "",
    end: str = "",
    duration_minutes: int | None = None,
    calendar: str | None = None,
    location: str | None = None,
    notes: str | None = None,
    tz_name: str | None = None,
    reference_utc: datetime | None = None,
) -> CalendarWriteRequest:
    tz = _default_tz(tz_name)
    ref = (reference_utc or datetime.now(timezone.utc)).astimezone(tz)
    clean_title = _sanitize_calendar_field(str(title or "").strip()) or ""
    if not clean_title:
        raise CalendarWriteValidationError("I need a title for the event.")
    start_dt = _parse_iso_local(start, tz=tz)
    if end:
        end_dt = _parse_iso_local(end, tz=tz)
    else:
        minutes = 60 if duration_minutes is None else int(duration_minutes)
        if minutes <= 0:
            raise CalendarWriteValidationError("Duration must be at least one minute.")
        end_dt = start_dt + timedelta(minutes=minutes)
    if end_dt <= start_dt:
        raise CalendarWriteValidationError("The end time must be after the start time.")
    if _needs_time_clarify(start_dt) or _friday_midnight_edge(ref, start_dt):
        raise CalendarWriteClarify(_CLARIFY_TIME)
    return CalendarWriteRequest(
        title=clean_title,
        start=start_dt,
        end=end_dt,
        calendar=_sanitize_calendar_field(str(calendar).strip()) if calendar else None,
        location=_sanitize_calendar_field(str(location).strip()) if location else None,
        notes=_sanitize_calendar_field(str(notes).strip()) if notes else None,
    )


def validate_update_request(
    *,
    event_id: str = "",
    title: str | None = None,
    start: str | None = None,
    end: str | None = None,
    duration_minutes: int | None = None,
    calendar: str | None = None,
    location: str | None = None,
    notes: str | None = None,
    tz_name: str | None = None,
    reference_utc: datetime | None = None,
) -> tuple[str, CalendarWriteRequest]:
    eid = str(event_id or "").strip()
    if not eid:
        raise CalendarWriteValidationError("I need the event id to move or update it.")
    if not any(v is not None for v in (title, start, end, duration_minutes, calendar, location, notes)):
        raise CalendarWriteValidationError("Tell me what to change about the event.")
    if not start:
        raise CalendarWriteValidationError("I need the new start time to move the event.")
    base = validate_create_request(
        title=title or "Updated event",
        start=start,
        end=end or "",
        duration_minutes=duration_minutes,
        calendar=calendar,
        location=location,
        notes=notes,
        tz_name=tz_name,
        reference_utc=reference_utc,
    )
    return eid, base


def format_event_plain_language(req: CalendarWriteRequest, *, verb: str = "schedule") -> str:
    when = (
        f"{req.start.strftime('%A, %B %-d').replace('  ', ' ')} "
        f"{req.start.strftime('%I:%M %p').lstrip('0')} – "
        f"{req.end.strftime('%I:%M %p').lstrip('0')}"
    )
    lines = [f"I'll {verb} {req.title!r} on {when}."]
    if req.calendar:
        lines.append(f"Calendar: {req.calendar}")
    if req.location:
        lines.append(f"Location: {req.location}")
    if req.notes:
        lines.append(f"Notes: {req.notes}")
    return "\n".join(lines)


_SCHEDULE_VERBS = re.compile(
    r"\b(?:put|add|schedule|book|set up|create|make)\b", re.I
)


def _next_weekday(day_index: int, ref: date) -> date:
    delta = (day_index - ref.weekday()) % 7
    if delta == 0:
        delta = 7
    return ref + timedelta(days=delta)


def _resolve_day_phrase(text: str, ref: date) -> date | None:
    low = text.lower()
    if "today" in low:
        return ref
    if "tomorrow" in low:
        return ref + timedelta(days=1)
    if _RE_NEXT_WEEK.search(low):
        return ref + timedelta(days=7 - ref.weekday())
    match = re.search(r"\bnext\s+(" + "|".join(_WD.keys()) + r")\b", low)
    if match:
        return _next_weekday(_WD[match.group(1)], ref)
    for name, idx in _WD.items():
        if re.search(rf"\b{re.escape(name)}\b", low):
            return _next_weekday(idx, ref)
    if m := _RE_NAMED_MONTH_DAY.search(text):
        month = _MONTHS[m.group(1).lower()]
        day = int(m.group(2))
        year = ref.year
        try:
            candidate = date(year, month, day)
        except ValueError:
            return None
        if candidate < ref:
            try:
                candidate = date(year + 1, month, day)
            except ValueError:
                return None
        return candidate
    if m := _RE_SLASH_DATE.search(text):
        month, day = int(m.group(1)), int(m.group(2))
        year = int(m.group(3)) if m.group(3) else ref.year
        if year < 100:
            year += 2000
        try:
            return date(year, month, day)
        except ValueError:
            return None
    if m := _RE_THE_ORDINAL.search(low):
        day = int(m.group(1))
        try:
            candidate = date(ref.year, ref.month, day)
        except ValueError:
            return None
        if candidate < ref:
            return None
        return candidate
    return None


def _parse_clock(text: str) -> tuple[int, int] | None:
    if re.search(r"\bnoon\b", text, re.I) and not _RE_CLOCK_BARE.search(text):
        return 12, 0
    if re.search(r"\bmidnight\b", text, re.I) and not _RE_CLOCK_BARE.search(text):
        return 0, 0
    if m := _RE_CLOCK_AT.search(text):
        if m.group(1) is None:
            if "noon" in m.group(0).lower():
                return 12, 0
            return 0, 0
        hour = int(m.group(1))
        minute = int(m.group(2) or 0)
        ampm = (m.group(3) or "").lower()
        if ampm == "p" and hour < 12:
            hour += 12
        if ampm == "a" and hour == 12:
            hour = 0
        return hour, minute
    if m := _RE_CLOCK_BARE.search(text):
        hour = int(m.group(1))
        minute = int(m.group(2) or 0)
        ampm = (m.group(3) or "").lower()
        if ampm == "p" and hour < 12:
            hour += 12
        if ampm == "a" and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
    return None


def _extract_title(text: str) -> str:
    stripped = _prepare_calendar_text(text).strip()
    low = stripped.lower()
    for prefix in (
        "put ",
        "add ",
        "schedule ",
        "book ",
        "set up ",
        "create ",
        "make ",
    ):
        if low.startswith(prefix):
            stripped = stripped[len(prefix) :].strip()
            break
    stripped = re.sub(r"\bon\s+my\s+calendar\b.*$", "", stripped, flags=re.I).strip()
    stripped = re.sub(r"\bto\s+my\s+calendar\b.*$", "", stripped, flags=re.I).strip()
    stripped = re.sub(r"\bon\s+the\s+calendar\b.*$", "", stripped, flags=re.I).strip()
    for token in (
        " tomorrow",
        " today",
        " next week",
        " next month",
    ):
        if token in stripped.lower():
            idx = stripped.lower().index(token)
            stripped = stripped[:idx].strip()
            break
    for name in sorted(_WD.keys(), key=len, reverse=True):
        pat = re.compile(rf"\b{re.escape(name)}\b.*$", re.I)
        if pat.search(stripped):
            stripped = pat.sub("", stripped).strip()
            break
    stripped = _RE_NAMED_MONTH_DAY.sub("", stripped)
    stripped = _RE_SLASH_DATE.sub("", stripped)
    stripped = _RE_THE_ORDINAL.sub("", stripped)
    stripped = re.sub(r"\bDec\.?\s+\d{1,2}\b", "", stripped, flags=re.I)
    stripped = re.sub(r"\bnext\b", "", stripped, flags=re.I)
    stripped = _RE_CLOCK_AT.sub("", stripped)
    stripped = _RE_CLOCK_BARE.sub("", stripped)
    stripped = re.sub(r"\bnoon\b|\bmidnight\b", "", stripped, flags=re.I)
    stripped = re.sub(r"\s+on\s*$", "", stripped, flags=re.I)
    stripped = re.sub(r"\s{2,}", " ", stripped).strip(" ,.-")
    return stripped or "Event"


def parse_schedule_phrase(
    text: str,
    *,
    tz_name: str = "UTC",
    reference_utc: datetime | None = None,
    default_duration_minutes: int = 60,
) -> ParsedSchedulePhrase:
    """Map natural scheduling phrasing to event fields (eval + routing helpers)."""
    tz = _default_tz(tz_name)
    ref = (reference_utc or datetime.now(timezone.utc)).astimezone(tz)
    prepared = _prepare_calendar_text(text)
    if not _SCHEDULE_VERBS.search(prepared):
        raise CalendarWriteValidationError("That does not look like a scheduling request.")
    day = _resolve_day_phrase(prepared, ref.date())
    if day is None:
        raise CalendarWriteClarify(_CLARIFY_DAY)
    clock = _parse_clock(prepared)
    if clock is None:
        raise CalendarWriteClarify(_CLARIFY_TIME)
    hour, minute = clock
    start = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
    end = start + timedelta(minutes=default_duration_minutes)
    title = _extract_title(prepared)
    title = _sanitize_calendar_field(title) or "Event"
    loc_match = re.search(r"\bat\s+([^,;]+?)(?:\s+on\s+|\s+at\s+\d|$)", prepared, re.I)
    location = None
    if loc_match:
        location = _sanitize_calendar_field(loc_match.group(1).strip())
    return ParsedSchedulePhrase(title=title, start=start, end=end, location=location)


class FakeCalendarWriteBackend:
    def __init__(self) -> None:
        self.events: dict[str, CalendarEvent] = {}
        self.permission: Literal["granted", "denied", "unavailable"] = "granted"
        self._seq = 0

    def create_event(self, request: CalendarWriteRequest) -> CalendarWriteOutcome:
        if self.permission != "granted":
            return CalendarWriteOutcome(False, _MSG_DENIED if self.permission == "denied" else _MSG_UNAVAILABLE)
        self._seq += 1
        eid = f"evt-{self._seq}"
        self.events[eid] = CalendarEvent(
            request.title,
            request.start,
            request.end,
            request.location,
            request.notes,
        )
        return CalendarWriteOutcome(
            True,
            f"Created calendar event {request.title!r} ({eid}).",
            event_id=eid,
        )

    def update_event(self, event_id: str, request: CalendarWriteRequest) -> CalendarWriteOutcome:
        if self.permission != "granted":
            return CalendarWriteOutcome(False, _MSG_DENIED if self.permission == "denied" else _MSG_UNAVAILABLE)
        if event_id not in self.events:
            return CalendarWriteOutcome(False, "I couldn't find that calendar event.")
        old = self.events[event_id]
        self.events[event_id] = CalendarEvent(
            request.title or old.title,
            request.start,
            request.end,
            request.location if request.location is not None else old.location,
            request.notes if request.notes is not None else old.notes,
        )
        return CalendarWriteOutcome(
            True,
            f"Updated calendar event {self.events[event_id].title!r} ({event_id}).",
            event_id=event_id,
        )


class EventKitCalendarWriteBackend:
    def create_event(self, request: CalendarWriteRequest) -> CalendarWriteOutcome:
        if sys.platform != "darwin":
            return CalendarWriteOutcome(False, _MSG_UNAVAILABLE)
        try:
            import EventKit  # type: ignore[import-not-found]
            from Foundation import NSDate  # type: ignore[import-not-found]
        except ImportError:
            return CalendarWriteOutcome(False, "EventKit bindings missing (pyobjc-framework-EventKit, MIT).")
        try:
            store = EventKit.EKEventStore.alloc().init()
            status = int(EventKit.EKEventStore.authorizationStatusForEntityType_(0))
            if status not in {3, 4}:
                return CalendarWriteOutcome(False, _MSG_DENIED)
            event = EventKit.EKEvent.eventWithEventStore_(store)
            event.setTitle_(request.title)
            event.setStartDate_(
                NSDate.dateWithTimeIntervalSince1970_(request.start.timestamp())
            )
            event.setEndDate_(NSDate.dateWithTimeIntervalSince1970_(request.end.timestamp()))
            if request.location:
                event.setLocation_(request.location)
            if request.notes:
                event.setNotes_(request.notes)
            cal = None
            if request.calendar:
                for item in store.calendarsForEntityType_(0) or []:
                    if str(item.title() or "").strip().lower() == request.calendar.lower():
                        cal = item
                        break
            if cal is not None:
                event.setCalendar_(cal)
            ok, err = store.saveEvent_span_error_(event, 0, None)
            if not ok:
                detail = str(err) if err is not None else "unknown error"
                logger.info("EventKit create failed: %s", detail)
                return CalendarWriteOutcome(False, "I couldn't save that event to Calendar just now.")
            eid = str(event.eventIdentifier() or "").strip()
            return CalendarWriteOutcome(
                True,
                f"Created calendar event {request.title!r}.",
                event_id=eid or None,
            )
        except Exception:
            logger.exception("EventKit write failed")
            return CalendarWriteOutcome(False, "I couldn't save that event to Calendar just now.")

    def update_event(self, event_id: str, request: CalendarWriteRequest) -> CalendarWriteOutcome:
        if sys.platform != "darwin":
            return CalendarWriteOutcome(False, _MSG_UNAVAILABLE)
        try:
            import EventKit  # type: ignore[import-not-found]
            from Foundation import NSDate  # type: ignore[import-not-found]
        except ImportError:
            return CalendarWriteOutcome(False, "EventKit bindings missing (pyobjc-framework-EventKit, MIT).")
        try:
            store = EventKit.EKEventStore.alloc().init()
            status = int(EventKit.EKEventStore.authorizationStatusForEntityType_(0))
            if status not in {3, 4}:
                return CalendarWriteOutcome(False, _MSG_DENIED)
            event = store.eventWithIdentifier_(event_id)
            if event is None:
                return CalendarWriteOutcome(False, "I couldn't find that calendar event.")
            event.setTitle_(request.title)
            event.setStartDate_(
                NSDate.dateWithTimeIntervalSince1970_(request.start.timestamp())
            )
            event.setEndDate_(NSDate.dateWithTimeIntervalSince1970_(request.end.timestamp()))
            if request.location is not None:
                event.setLocation_(request.location or "")
            if request.notes is not None:
                event.setNotes_(request.notes or "")
            ok, err = store.saveEvent_span_error_(event, 0, None)
            if not ok:
                detail = str(err) if err is not None else "unknown error"
                logger.info("EventKit update failed: %s", detail)
                return CalendarWriteOutcome(False, "I couldn't update that calendar event just now.")
            return CalendarWriteOutcome(
                True,
                f"Updated calendar event {request.title!r}.",
                event_id=event_id,
            )
        except Exception:
            logger.exception("EventKit update failed")
            return CalendarWriteOutcome(False, "I couldn't update that calendar event just now.")


_TEST_WRITE_BACKEND: FakeCalendarWriteBackend | None = None


def set_calendar_write_backend_for_tests(backend: FakeCalendarWriteBackend | None) -> None:
    global _TEST_WRITE_BACKEND
    _TEST_WRITE_BACKEND = backend


def reset_calendar_write_backend_for_tests() -> None:
    set_calendar_write_backend_for_tests(None)


def _backend() -> CalendarWriteBackend:
    if _TEST_WRITE_BACKEND is not None:
        return _TEST_WRITE_BACKEND
    return EventKitCalendarWriteBackend()


def _approval_id_from_kwargs(kwargs: dict) -> str:
    return str(kwargs.get("action_id") or kwargs.get("_hearth_approval_id") or "").strip()


def execute_create_event(
    request: CalendarWriteRequest,
    *,
    approval_id: str = "",
) -> str:
    if not nb_calendar_write_enabled():
        return "Calendar write is disabled (HEARTH_NB_CALENDAR_WRITE_ENABLED=false)."
    aid = str(approval_id or "").strip()
    if aid:
        state, existing_id, prior = begin_calendar_write(aid, action="create_event")
        if state == CalendarWriteIdempotency.DUPLICATE and prior:
            return prior
        if state == CalendarWriteIdempotency.IN_FLIGHT:
            return "That calendar change is already in progress."
    outcome = _backend().create_event(request)
    if outcome.ok and aid and outcome.event_id:
        complete_calendar_write(
            aid,
            event_id=outcome.event_id,
            outcome_message=outcome.message,
            action="create_event",
        )
    return outcome.message


def execute_update_event(
    event_id: str,
    request: CalendarWriteRequest,
    *,
    approval_id: str = "",
) -> str:
    if not nb_calendar_write_enabled():
        return "Calendar write is disabled (HEARTH_NB_CALENDAR_WRITE_ENABLED=false)."
    aid = str(approval_id or "").strip()
    if aid:
        state, _, prior = begin_calendar_write(aid, action="update_event")
        if state == CalendarWriteIdempotency.DUPLICATE and prior:
            return prior
        if state == CalendarWriteIdempotency.IN_FLIGHT:
            return "That calendar change is already in progress."
    outcome = _backend().update_event(event_id, request)
    if outcome.ok and aid:
        complete_calendar_write(
            aid,
            event_id=event_id,
            outcome_message=outcome.message,
            action="update_event",
        )
    return outcome.message


def calendar_write_tools_offered() -> bool:
    return nb_calendar_write_enabled()