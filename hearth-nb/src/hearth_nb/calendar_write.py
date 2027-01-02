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
from hearth_nb import connection_scopes
from hearth_nb.calendar_event_registry import (
    StoredCalendarEvent,
    get_stored_calendar_event,
    rekey_calendar_event,
    store_calendar_event,
)
from hearth_nb.calendar_write_idempotency import (
    CalendarWriteIdempotency,
    abandon_calendar_write,
    begin_calendar_write,
    complete_calendar_write,
    get_bound_event_id,
)
from hearth_nb.flags import flag_env_value

logger = logging.getLogger(__name__)

HEARTH_NB_CALENDAR_WRITE_ENABLED = "HEARTH_NB_CALENDAR_WRITE_ENABLED"
_ACTIVITY_DESTINATION_FLAG = "HEARTH_NB_CALENDAR_CREATE_ACTIVITY_DESTINATION_ENABLED"
_CALENDAR_APPROVAL_TTL_SECONDS = 300

_MSG_DENIED = (
    "Calendar write access isn't granted yet. Open System Settings → Privacy & Security → "
    "Calendars and allow Hearth, then ask again."
)
_MSG_UNAVAILABLE = "I can't change Calendar on this machine."
_CLARIFY_TIME = "What time should it start?"
_CLARIFY_DAY = CALENDAR_DAY_UNRESOLVED_MSG
_CLARIFY_CALENDAR = "Which calendar should I use?"
_MSG_UNKNOWN_EVENT_ID = (
    "I can only move calendar events Hearth created. I don't have that event id on file."
)


class CalendarWriteValidationError(Exception):
    def __init__(self, user_message: str) -> None:
        super().__init__(user_message)
        self.user_message = user_message


class CalendarWriteClarify(Exception):
    def __init__(self, question: str) -> None:
        super().__init__(question)
        self.question = question


class CalendarWriteAmbiguousTime(CalendarWriteClarify):
    """The request gives a clock time without a meridiem."""


@dataclass(frozen=True)
class CalendarWriteRequest:
    start: datetime
    end: datetime
    title: str | None = None
    calendar: str | None = None
    location: str | None = None
    notes: str | None = None


@dataclass(frozen=True)
class CalendarWriteOutcome:
    ok: bool
    message: str
    event_id: str | None = None
    calendar_title: str | None = None


@dataclass(frozen=True)
class ParsedSchedulePhrase:
    title: str
    start: datetime
    end: datetime
    location: str | None = None


class CalendarWriteBackend(Protocol):
    def list_calendar_titles(self) -> tuple[str, ...]: ...

    def default_calendar_title(self) -> str | None: ...

    def create_event(self, request: CalendarWriteRequest) -> CalendarWriteOutcome: ...

    def update_event(
        self, event_id: str, request: CalendarWriteRequest
    ) -> CalendarWriteOutcome: ...

    def get_event(self, event_id: str) -> dict | None: ...

    def delete_event(self, event_id: str) -> bool: ...

    def calendar_title(self, calendar_id: str) -> str | None: ...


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


def _calendar_write_access_denied() -> bool:
    backend = _backend()
    if isinstance(backend, FakeCalendarWriteBackend):
        return backend.permission == "denied"
    if sys.platform != "darwin":
        return False
    try:
        import EventKit  # type: ignore[import-not-found]
    except ImportError:
        return False
    try:
        status = int(EventKit.EKEventStore.authorizationStatusForEntityType_(0))
        return status not in {3, 4}
    except Exception:
        logger.exception("EventKit authorization check failed")
        return False


def _validate_named_calendar(name: str | None) -> str | None:
    if not name or not str(name).strip():
        return None
    cleaned = _sanitize_calendar_field(str(name).strip())
    if not cleaned:
        raise CalendarWriteValidationError("I need a valid calendar name.")
    titles = _backend().list_calendar_titles()
    if not titles:
        if _calendar_write_access_denied():
            raise CalendarWriteValidationError(_MSG_DENIED)
        raise CalendarWriteClarify(_CLARIFY_CALENDAR)
    matches = [t for t in titles if t.lower() == cleaned.lower()]
    if not matches:
        raise CalendarWriteClarify(
            f"I don't see a calendar named {cleaned!r}. {_CLARIFY_CALENDAR}"
        )
    return matches[0]


def _resolve_default_calendar_for_create() -> str:
    if _calendar_write_access_denied():
        raise CalendarWriteValidationError(_MSG_DENIED)
    title = _backend().default_calendar_title()
    cleaned = _sanitize_calendar_field(str(title or "").strip()) if title else ""
    if not cleaned:
        raise CalendarWriteValidationError("I couldn't find a default calendar to save to.")
    return cleaned


def validate_event_time_range(start: datetime, end: datetime, *, reference: datetime) -> None:
    """Check localized event times without resolving a calendar or writing an event."""
    if end <= start:
        raise CalendarWriteValidationError("The end time must be after the start time.")
    if _needs_time_clarify(start) or _friday_midnight_edge(reference, start):
        raise CalendarWriteClarify(_CLARIFY_TIME)


def _validate_event_times(
    *,
    start: str,
    end: str,
    duration_minutes: int | None,
    tz_name: str | None,
    reference_utc: datetime | None,
    default_duration: timedelta | None = None,
) -> tuple[datetime, datetime]:
    tz = _default_tz(tz_name)
    ref = (reference_utc or datetime.now(timezone.utc)).astimezone(tz)
    start_dt = _parse_iso_local(start, tz=tz)
    if end:
        end_dt = _parse_iso_local(end, tz=tz)
    elif default_duration is not None:
        end_dt = start_dt + default_duration
    else:
        minutes = 60 if duration_minutes is None else int(duration_minutes)
        if minutes <= 0:
            raise CalendarWriteValidationError("Duration must be at least one minute.")
        end_dt = start_dt + timedelta(minutes=minutes)
    validate_event_time_range(start_dt, end_dt, reference=ref)
    return start_dt, end_dt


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
    clean_title = _sanitize_calendar_field(str(title or "").strip()) or ""
    if not clean_title:
        raise CalendarWriteValidationError("I need a title for the event.")
    start_dt, end_dt = _validate_event_times(
        start=start,
        end=end,
        duration_minutes=duration_minutes,
        tz_name=tz_name,
        reference_utc=reference_utc,
    )
    resolved_calendar = _validate_named_calendar(calendar)
    if resolved_calendar is None:
        resolved_calendar = _resolve_default_calendar_for_create()
    return CalendarWriteRequest(
        title=clean_title,
        start=start_dt,
        end=end_dt,
        calendar=resolved_calendar,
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
    stored = get_stored_calendar_event(eid)
    if stored is None:
        raise CalendarWriteValidationError(_MSG_UNKNOWN_EVENT_ID)
    if not any(v is not None for v in (title, start, end, duration_minutes, calendar, location, notes)):
        raise CalendarWriteValidationError("Tell me what to change about the event.")
    if not start:
        raise CalendarWriteValidationError("I need the new start time to move the event.")
    clean_title: str | None
    if title is None:
        clean_title = None
    else:
        clean_title = _sanitize_calendar_field(str(title).strip()) or ""
        if not clean_title:
            raise CalendarWriteValidationError("I need a non-empty title when changing the title.")
    duration_override: timedelta | None = None
    if not end and duration_minutes is None:
        duration_override = stored.end - stored.start
    start_dt, end_dt = _validate_event_times(
        start=start,
        end=end or "",
        duration_minutes=duration_minutes,
        tz_name=tz_name,
        reference_utc=reference_utc,
        default_duration=duration_override,
    )
    cal = _validate_named_calendar(calendar) if calendar is not None else None
    return eid, CalendarWriteRequest(
        title=clean_title,
        start=start_dt,
        end=end_dt,
        calendar=cal,
        location=_sanitize_calendar_field(str(location).strip()) if location is not None else None,
        notes=_sanitize_calendar_field(str(notes).strip()) if notes is not None else None,
    )


def _format_when_range(start: datetime, end: datetime) -> str:
    start_time = start.strftime("%I:%M %p").lstrip("0")
    end_time = end.strftime("%I:%M %p").lstrip("0")
    if start.date() == end.date():
        date_part = start.strftime("%A, %B %-d, %Y").replace("  ", " ")
        return f"{date_part} {start_time} – {end_time}"
    start_part = (
        f"{start.strftime('%A, %B %-d, %Y').replace('  ', ' ')} {start_time}"
    )
    end_part = f"{end.strftime('%A, %B %-d, %Y').replace('  ', ' ')} {end_time}"
    return f"{start_part} – {end_part}"


def format_event_plain_language(req: CalendarWriteRequest, *, verb: str = "schedule") -> str:
    when = _format_when_range(req.start, req.end)
    if req.title:
        lines = [f"I'll {verb} {req.title!r} on {when}."]
    else:
        lines = [f"I'll {verb} the event on {when}."]
    if req.calendar:
        lines.append(f"Calendar: {req.calendar}")
    if req.location:
        lines.append(f"Location: {req.location}")
    if req.notes:
        lines.append(f"Notes: {req.notes}")
    return "\n".join(lines)


def format_update_approval(stored: StoredCalendarEvent, req: CalendarWriteRequest) -> str:
    lines = [
        f"I'll move {stored.title!r} from {_format_when_range(stored.start, stored.end)} "
        f"to {_format_when_range(req.start, req.end)}.",
        f"Event id: {stored.event_id}",
    ]
    if req.title is not None and req.title != stored.title:
        lines.append(f"Rename to: {req.title!r}")
    if req.calendar:
        lines.append(f"Calendar: {req.calendar}")
    if req.location:
        lines.append(f"Location: {req.location}")
    if req.notes:
        lines.append(f"Notes: {req.notes}")
    return "\n".join(lines)


def calendar_gated_preapproval(tool_name: str, kwargs: dict) -> str | None:
    """Validate calendar tools before approval; return user message or None if ok."""
    from hearth_nb.reminders.runtime import default_user_timezone

    try:
        if tool_name == "create_event":
            validate_create_request(
                title=str(kwargs.get("title") or ""),
                start=str(kwargs.get("start") or ""),
                end=str(kwargs.get("end") or ""),
                duration_minutes=kwargs.get("duration_minutes"),
                calendar=kwargs.get("calendar"),
                location=kwargs.get("location"),
                notes=kwargs.get("notes"),
                tz_name=default_user_timezone(),
            )
        elif tool_name == "update_event":
            validate_update_request(
                event_id=str(kwargs.get("event_id") or ""),
                title=kwargs.get("title"),
                start=kwargs.get("start"),
                end=kwargs.get("end"),
                duration_minutes=kwargs.get("duration_minutes"),
                calendar=kwargs.get("calendar"),
                location=kwargs.get("location"),
                notes=kwargs.get("notes"),
                tz_name=default_user_timezone(),
            )
        else:
            return None
    except CalendarWriteClarify as exc:
        return exc.question
    except CalendarWriteValidationError as exc:
        return exc.user_message
    return None


def _merged_request_after_update(
    stored: StoredCalendarEvent, request: CalendarWriteRequest
) -> CalendarWriteRequest:
    return CalendarWriteRequest(
        title=request.title if request.title is not None else stored.title,
        start=request.start,
        end=request.end,
        calendar=request.calendar if request.calendar is not None else stored.calendar,
        location=request.location if request.location is not None else stored.location,
        notes=request.notes if request.notes is not None else stored.notes,
    )


_SCHEDULE_VERBS = re.compile(
    r"\b(?:put|add|schedule|book|set up|create|make)\b", re.I
)
_CLOCK_DAY = "|".join((
    r"\b(?:today|tomorrow|" + "|".join(_WD) + r")\b",
    _RE_NEXT_WEEK.pattern,
    _RE_NAMED_MONTH_DAY.pattern,
    _RE_SLASH_DATE.pattern,
    _RE_THE_ORDINAL.pattern,
))
_AMBIGUOUS_CLOCK = re.compile(
    rf"(?:\bat\s+|(?P<day>{_CLOCK_DAY})\s+)"
    r"(?:0?[1-9]|1[0-2])(?::[0-5]\d)?"
    rf"(?=\s*(?:$|[?!,]|\.(?!\d))|\s+(?:at|on|in|to|for|please)\b|\s+(?:{_CLOCK_DAY})"
    r"|\s+(?P<conjunction>and|or)\b)",
    re.I,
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


_POLITE_LEAD = re.compile(
    r"^(?:(?:hey|hi|ok(?:ay)?)\s*,?\s+)?(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?|please\s+)",
    re.I,
)


def _extract_title(text: str) -> str:
    stripped = _prepare_calendar_text(text).strip()
    stripped = _POLITE_LEAD.sub("", stripped).strip()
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
        ambiguous = _AMBIGUOUS_CLOCK.search(prepared)
        if ambiguous and not ambiguous["conjunction"]:
            without_clock = (
                prepared[: ambiguous.start()]
                + (ambiguous["day"] or "")
                + prepared[ambiguous.end() :]
            )
            if _sanitize_calendar_field(_extract_title(without_clock)) not in (None, "Event"):
                raise CalendarWriteAmbiguousTime(_CLARIFY_TIME)
        raise CalendarWriteClarify(_CLARIFY_TIME)
    hour, minute = clock
    start = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
    end = start + timedelta(minutes=default_duration_minutes)
    title = _extract_title(prepared)
    title = _sanitize_calendar_field(title) or "Event"
    location = _extract_location_from_phrase(prepared)
    return ParsedSchedulePhrase(title=title, start=start, end=end, location=location)


def _looks_like_time_after_at(text: str) -> bool:
    chunk = text.strip()
    if not chunk:
        return True
    if re.search(r"\bnoon\b|\bmidnight\b", chunk, re.I):
        return True
    return _parse_clock(chunk) is not None or _parse_clock(f"at {chunk}") is not None


def _location_after_leading_time(candidate: str) -> str | None:
    parts = re.split(r"\s+at\s+", candidate.strip(), maxsplit=1, flags=re.I)
    if len(parts) != 2:
        return None
    head, tail = parts[0].strip(), parts[1].strip()
    if not head or not tail or not _looks_like_time_after_at(head):
        return None
    cleaned = _sanitize_calendar_field(tail)
    return cleaned or None


def _location_before_trailing_time(candidate: str) -> str | None:
    match = re.match(
        r"^(.+?)\s+at\s+(?:noon|midnight|\d{1,2}(?::\d{2})?\s*(?:am|pm)?)\s*$",
        candidate.strip(),
        flags=re.I,
    )
    if not match:
        return None
    cleaned = _sanitize_calendar_field(match.group(1).strip())
    return cleaned or None


def _extract_location_from_phrase(prepared: str) -> str | None:
    for match in re.finditer(r"\bat\s+([^,;]+)", prepared, re.I):
        candidate = match.group(1).strip()
        for extractor in (_location_after_leading_time, _location_before_trailing_time):
            cleaned = extractor(candidate)
            if cleaned:
                return cleaned
        if _looks_like_time_after_at(candidate):
            continue
        cleaned = _sanitize_calendar_field(candidate)
        if cleaned:
            return cleaned
    return None


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


_TITLE_WHEN = re.compile(
    r"\b(?:today|tonight|tomorrow|noon|midnight|"
    + "|".join(sorted(_WD, key=len, reverse=True))
    + r")\b",
    re.I,
)


def _model_title_is_raw_request(title: str) -> bool:
    """True when the model pasted the request ("Book haircut Saturday 11am") as the title."""
    low = title.strip().lower()
    if not low:
        return True
    if _SCHEDULE_VERBS.match(low):
        return True
    return bool(_TITLE_WHEN.search(low) or _RE_CLOCK_BARE.search(low) or _RE_CLOCK_AT.search(low))


def ground_create_event_kwargs(
    kwargs: dict,
    *,
    user_text: str,
    tz_name: str,
    reference_utc: datetime | None = None,
) -> dict:
    """Take the start (and a raw-request title) from the user's words (HEA-97).

    The model has no reliable clock: on the Mac llama3.2 sent 2023 dates for
    "Saturday 11am". When the user's message parses to one start time, that
    time wins and the model's duration is kept. Anything unparseable is left
    for the tool's own validation and clarifying questions.
    """
    try:
        parsed = parse_schedule_phrase(
            user_text, tz_name=tz_name, reference_utc=reference_utc or _now_utc()
        )
    except (CalendarWriteClarify, CalendarWriteValidationError):
        return kwargs
    tz = _default_tz(tz_name)
    out = dict(kwargs)
    model_start: datetime | None = None
    try:
        model_start = _parse_iso_local(str(kwargs.get("start") or ""), tz=tz)
    except (CalendarWriteClarify, CalendarWriteValidationError, ValueError):
        model_start = None
    if model_start != parsed.start:
        length = parsed.end - parsed.start
        raw_end = str(kwargs.get("end") or "")
        if raw_end and model_start is not None:
            try:
                model_length = _parse_iso_local(raw_end, tz=tz) - model_start
            except (CalendarWriteClarify, CalendarWriteValidationError, ValueError):
                model_length = timedelta(0)
            if timedelta(0) < model_length <= timedelta(hours=24):
                length = model_length
        out["start"] = parsed.start.isoformat()
        if kwargs.get("duration_minutes") and not raw_end:
            out.pop("end", None)
        else:
            out["end"] = (parsed.start + length).isoformat()
    if parsed.title != "Event" and _model_title_is_raw_request(str(kwargs.get("title") or "")):
        out["title"] = parsed.title
    if parsed.location and not kwargs.get("location"):
        out["location"] = parsed.location
    return out


def ground_create_event_kwargs_from_turn(kwargs: dict) -> dict:
    """``ground_create_event_kwargs`` with the current turn's text and time zone."""
    from hearth_nb.calendar_availability import booking_availability_request
    from hearth_nb.reminders import runtime as reminders_runtime

    ctx = reminders_runtime.get_reminder_turn_context()
    if ctx is None or not (ctx.user_turn_text or "").strip():
        return kwargs
    # The availability handler already selected the slot from calendar results.
    if booking_availability_request(ctx.user_turn_text) is not None:
        return kwargs
    return ground_create_event_kwargs(
        kwargs,
        user_text=ctx.user_turn_text,
        tz_name=reminders_runtime.default_user_timezone(),
    )


class FakeCalendarWriteBackend:
    def __init__(
        self,
        *,
        calendar_titles: tuple[str, ...] = ("Work", "Home"),
        fail_writes: bool = False,
        empty_event_id: bool = False,
    ) -> None:
        self.events: dict[str, CalendarEvent] = {}
        self.event_calendars: dict[str, str] = {}
        self._calendar_titles = calendar_titles
        self.permission: Literal["granted", "denied", "unavailable"] = "granted"
        self.fail_writes = fail_writes
        self.empty_event_id = empty_event_id
        self.update_call_count = 0
        self._seq = 0
        self._calendar_ids = {title: f"cal:{title}" for title in calendar_titles}

    def list_calendar_titles(self) -> tuple[str, ...]:
        return tuple(t for t in self._calendar_titles if connection_scopes.permits_calendar(self._calendar_ids.get(t, "")))

    def rename_calendar(self, old: str, new: str) -> None:
        self._calendar_ids[new] = self._calendar_ids.pop(old)
        self._calendar_titles = tuple(new if t == old else t for t in self._calendar_titles)
        self.event_calendars = {k: new if v == old else v for k, v in self.event_calendars.items()}

    def calendar_title(self, calendar_id: str) -> str | None:
        return next((t for t, i in self._calendar_ids.items() if i == calendar_id), None)

    def get_event(self, event_id: str) -> dict | None:
        if self.permission != "granted":
            raise PermissionError("calendar")
        event = self.events.get(event_id)
        if event is None:
            return None
        calendar = self.event_calendars.get(event_id, "")
        if not connection_scopes.permits_calendar(self._calendar_ids.get(calendar, "")):
            return None
        return {
            "title": event.title,
            "start": event.start_local.timestamp(),
            "end": event.end_local.timestamp(),
            "location": event.location or "",
            "notes": event.notes or "",
            "calendar": calendar,
            "calendar_id": self._calendar_ids.get(calendar, ""),
        }

    def delete_event(self, event_id: str) -> bool:
        if self.fail_writes or self.permission != "granted":
            return False
        calendar = self.event_calendars.get(event_id, "")
        if event_id not in self.events or not connection_scopes.permits_calendar(self._calendar_ids.get(calendar, "")):
            return False
        self.event_calendars.pop(event_id, None)
        return self.events.pop(event_id, None) is not None

    def default_calendar_title(self) -> str | None:
        if self.permission != "granted":
            return None
        return self._calendar_titles[0] if self._calendar_titles else None

    def create_event(self, request: CalendarWriteRequest) -> CalendarWriteOutcome:
        if self.fail_writes:
            return CalendarWriteOutcome(False, "I couldn't save that event to Calendar just now.")
        if self.permission != "granted":
            return CalendarWriteOutcome(False, _MSG_DENIED if self.permission == "denied" else _MSG_UNAVAILABLE)
        target = request.calendar or (self._calendar_titles[0] if self._calendar_titles else "")
        if not connection_scopes.permits_calendar(self._calendar_ids.get(target, "")):
            return CalendarWriteOutcome(False, connection_scopes.denied("Choose an available calendar in Connections."))
        self._seq += 1
        eid = f"evt-{self._seq}"
        title = request.title or "Event"
        self.events[eid] = CalendarEvent(
            title,
            request.start,
            request.end,
            request.location,
            request.notes,
        )
        if request.calendar:
            self.event_calendars[eid] = request.calendar
        return CalendarWriteOutcome(
            True,
            f"Created calendar event {title!r} ({eid}).",
            event_id="" if self.empty_event_id else eid,
            calendar_title=target if flag_env_value(_ACTIVITY_DESTINATION_FLAG) else None,
        )

    def update_event(self, event_id: str, request: CalendarWriteRequest) -> CalendarWriteOutcome:
        self.update_call_count += 1
        if self.fail_writes:
            return CalendarWriteOutcome(False, "I couldn't update that calendar event just now.")
        if self.permission != "granted":
            return CalendarWriteOutcome(False, _MSG_DENIED if self.permission == "denied" else _MSG_UNAVAILABLE)
        if event_id not in self.events:
            return CalendarWriteOutcome(False, "I couldn't find that calendar event.")
        current = self.event_calendars.get(event_id, "")
        destination = request.calendar or current
        if not connection_scopes.permits_calendar(self._calendar_ids.get(current, "")) or not connection_scopes.permits_calendar(self._calendar_ids.get(destination, "")):
            return CalendarWriteOutcome(False, connection_scopes.denied("Choose an available calendar in Connections."))
        old = self.events[event_id]
        new_title = old.title if request.title is None else request.title
        self.events[event_id] = CalendarEvent(
            new_title,
            request.start,
            request.end,
            request.location if request.location is not None else old.location,
            request.notes if request.notes is not None else old.notes,
        )
        out_id = event_id
        if request.calendar:
            prior = self.event_calendars.get(event_id)
            self.event_calendars[event_id] = request.calendar
            if prior != request.calendar:
                self._seq += 1
                out_id = f"evt-{self._seq}"
                self.events[out_id] = self.events.pop(event_id)
                self.event_calendars[out_id] = self.event_calendars.pop(event_id)
        return CalendarWriteOutcome(
            True,
            f"Updated calendar event {new_title!r} ({out_id}).",
            event_id=out_id,
        )


class EventKitCalendarWriteBackend:
    def _authorized_store(self) -> object:
        import EventKit  # type: ignore[import-not-found]

        store = EventKit.EKEventStore.alloc().init()
        if int(EventKit.EKEventStore.authorizationStatusForEntityType_(0)) not in {3, 4}:
            raise PermissionError("calendar")
        return store

    def calendar_title(self, calendar_id: str) -> str | None:
        store = self._authorized_store()
        for item in store.calendarsForEntityType_(0) or []:  # type: ignore[attr-defined]
            if str(item.calendarIdentifier() or "") == calendar_id:
                return str(item.title() or "").strip() or None
        return None

    def get_event(self, event_id: str) -> dict | None:
        event = self._authorized_store().eventWithIdentifier_(event_id)  # type: ignore[attr-defined]
        if event is None:
            return None
        calendar = event.calendar()
        calendar_id = str(calendar.calendarIdentifier() or "") if calendar is not None else ""
        if not connection_scopes.permits_calendar(calendar_id):
            return None
        place = event.structuredLocation()
        return {
            "title": str(event.title() or ""),
            "start": float(event.startDate().timeIntervalSince1970()),
            "end": float(event.endDate().timeIntervalSince1970()),
            "location": str(event.location() or ""),
            "notes": str(event.notes() or ""),
            "calendar": str(event.calendar().title() or ""),
            "calendar_id": str(event.calendar().calendarIdentifier() or ""),
            "geo": bool(place is not None and place.geoLocation() is not None),
            "all_day": bool(event.isAllDay()),
            "url": str(event.URL() or ""),
            "alarms": len(event.alarms() or []),
            "attendees": len(event.attendees() or []),
            "recurring": bool(event.hasRecurrenceRules()),
        }

    def delete_event(self, event_id: str) -> bool:
        store = self._authorized_store()
        event = store.eventWithIdentifier_(event_id)  # type: ignore[attr-defined]
        if event is None:
            return False
        calendar = event.calendar()
        if not connection_scopes.permits_calendar(str(calendar.calendarIdentifier() or "") if calendar is not None else ""):
            return False
        ok, err = store.removeEvent_span_error_(event, 0, None)  # type: ignore[attr-defined]
        if not ok:
            logger.info("EventKit delete failed: %s", err)
        return bool(ok)

    def default_calendar_title(self) -> str | None:
        if sys.platform != "darwin":
            return None
        try:
            import EventKit  # type: ignore[import-not-found]
        except ImportError:
            return None
        try:
            store = EventKit.EKEventStore.alloc().init()
            status = int(EventKit.EKEventStore.authorizationStatusForEntityType_(0))
            if status not in {3, 4}:
                return None
            default = store.defaultCalendarForNewEvents()
            if default is None:
                return None
            return str(default.title() or "").strip() or None
        except Exception:
            logger.exception("EventKit default calendar lookup failed")
            return None

    def list_calendar_titles(self) -> tuple[str, ...]:
        if sys.platform != "darwin":
            return ()
        try:
            import EventKit  # type: ignore[import-not-found]
        except ImportError:
            return ()
        try:
            store = EventKit.EKEventStore.alloc().init()
            titles = [
                str(item.title() or "").strip()
                for item in store.calendarsForEntityType_(0) or []
                if str(item.title() or "").strip()
                and connection_scopes.permits_calendar(str(item.calendarIdentifier() or ""))
            ]
            return tuple(sorted(set(titles)))
        except Exception:
            logger.exception("EventKit calendar list failed")
            return ()

    def _resolve_ek_calendar(self, store: object, name: str | None) -> object | None:
        if not name:
            return None
        import EventKit  # type: ignore[import-not-found]

        for item in store.calendarsForEntityType_(0) or []:  # type: ignore[attr-defined]
            if str(item.title() or "").strip().lower() == name.lower():
                return item
        return None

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
            event.setTitle_(request.title or "Event")
            event.setStartDate_(
                NSDate.dateWithTimeIntervalSince1970_(request.start.timestamp())
            )
            event.setEndDate_(NSDate.dateWithTimeIntervalSince1970_(request.end.timestamp()))
            if request.location:
                event.setLocation_(request.location)
            if request.notes:
                event.setNotes_(request.notes)
            if request.calendar:
                cal = self._resolve_ek_calendar(store, request.calendar)
                if cal is None:
                    return CalendarWriteOutcome(
                        False,
                        f"I don't see a calendar named {request.calendar!r}. {_CLARIFY_CALENDAR}",
                    )
            else:
                cal = store.defaultCalendarForNewEvents()
                if cal is None:
                    return CalendarWriteOutcome(
                        False,
                        "I couldn't find a default calendar to save to.",
                    )
            if not connection_scopes.permits_calendar(str(cal.calendarIdentifier() or "")):
                return CalendarWriteOutcome(False, connection_scopes.denied("Choose an available calendar in Connections."))
            event.setCalendar_(cal)
            ok, err = store.saveEvent_span_error_(event, 0, None)
            if not ok:
                detail = str(err) if err is not None else "unknown error"
                logger.info("EventKit create failed: %s", detail)
                return CalendarWriteOutcome(False, "I couldn't save that event to Calendar just now.")
            eid = str(event.eventIdentifier() or "").strip()
            display_title = request.title or "Event"
            if eid:
                msg = f"Created calendar event {display_title!r} ({eid})."
            else:
                msg = "Calendar saved the event but I couldn't read its id."
            calendar_title = None
            if eid and flag_env_value(_ACTIVITY_DESTINATION_FLAG):
                try:
                    calendar_title = str(cal.title() or "").strip() or None
                except Exception:
                    # An unreadable title must not turn a successful save into a failed write.
                    logger.warning("Could not read the saved calendar title for Activity")
            return CalendarWriteOutcome(True, msg, event_id=eid or None, calendar_title=calendar_title)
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
            current = event.calendar()
            if not connection_scopes.permits_calendar(str(current.calendarIdentifier() or "") if current is not None else ""):
                return CalendarWriteOutcome(False, connection_scopes.denied("Choose an available calendar in Connections."))
            if request.calendar:
                destination = self._resolve_ek_calendar(store, request.calendar)
                if destination is None:
                    return CalendarWriteOutcome(
                        False,
                        f"I don't see a calendar named {request.calendar!r}. {_CLARIFY_CALENDAR}",
                    )
                if not connection_scopes.permits_calendar(str(destination.calendarIdentifier() or "")):
                    return CalendarWriteOutcome(False, connection_scopes.denied("Choose an available calendar in Connections."))
            if request.title is not None:
                event.setTitle_(request.title)
            event.setStartDate_(
                NSDate.dateWithTimeIntervalSince1970_(request.start.timestamp())
            )
            event.setEndDate_(NSDate.dateWithTimeIntervalSince1970_(request.end.timestamp()))
            if request.location is not None:
                event.setLocation_(request.location or "")
                if not request.location:
                    event.setStructuredLocation_(None)  # no stale map text
            if request.notes is not None:
                event.setNotes_(request.notes or "")
            if request.calendar:
                cal = self._resolve_ek_calendar(store, request.calendar)
                if cal is None:
                    return CalendarWriteOutcome(
                        False,
                        f"I don't see a calendar named {request.calendar!r}. {_CLARIFY_CALENDAR}",
                    )
                event.setCalendar_(cal)
            ok, err = store.saveEvent_span_error_(event, 0, None)
            if not ok:
                detail = str(err) if err is not None else "unknown error"
                logger.info("EventKit update failed: %s", detail)
                return CalendarWriteOutcome(False, "I couldn't update that calendar event just now.")
            out_id = str(event.eventIdentifier() or "").strip() or event_id
            display = request.title if request.title is not None else str(event.title() or "Event")
            return CalendarWriteOutcome(
                True,
                f"Updated calendar event {display!r} ({out_id}).",
                event_id=out_id,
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
    chat_id: str = "",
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
    if outcome.ok:
        if not outcome.event_id:
            msg = (
                "Calendar saved the event but I couldn't read its id, "
                "so I can't track it for updates."
            )
            if aid:
                complete_calendar_write(
                    aid,
                    event_id="",
                    outcome_message=msg,
                    action="create_event",
                )
            return msg
        store_calendar_event(
            outcome.event_id,
            title=request.title or "Event",
            start=request.start,
            end=request.end,
            calendar=request.calendar,
            location=request.location,
            notes=request.notes,
        )
        if aid:
            complete_calendar_write(
                aid,
                event_id=outcome.event_id,
                outcome_message=outcome.message,
                action="create_event",
            )
        from hearth_nb.calendar_undo import record_write

        record_write(
            chat_id,
            "calendar_create",
            event_id=outcome.event_id,
            title=request.title or "Event",
            approval_id=aid,
            destination=outcome.calendar_title,
        )
    elif aid:
        abandon_calendar_write(aid)
    return outcome.message


def execute_update_event(
    event_id: str,
    request: CalendarWriteRequest,
    *,
    approval_id: str = "",
    chat_id: str = "",
) -> str:
    if not nb_calendar_write_enabled():
        return "Calendar write is disabled (HEARTH_NB_CALENDAR_WRITE_ENABLED=false)."
    eid = str(event_id or "").strip()
    stored = get_stored_calendar_event(eid)
    if stored is None:
        return _MSG_UNKNOWN_EVENT_ID
    aid = str(approval_id or "").strip()
    if aid:
        bound = get_bound_event_id(aid)
        if bound is not None and bound != eid:
            return "That event doesn't match the approved calendar change."
        state, _, prior = begin_calendar_write(
            aid, action="update_event", bound_event_id=eid
        )
        if state == CalendarWriteIdempotency.DUPLICATE and prior:
            return prior
        if state == CalendarWriteIdempotency.EVENT_MISMATCH:
            return "That event doesn't match the approved calendar change."
        if state == CalendarWriteIdempotency.IN_FLIGHT:
            return "That calendar change is already in progress."
    from hearth_nb.calendar_undo import record_write, snapshot

    before = snapshot(eid) if chat_id else None
    outcome = _backend().update_event(eid, request)
    if outcome.ok:
        merged = _merged_request_after_update(stored, request)
        actual_id = str(outcome.event_id or eid).strip() or eid
        rekey_calendar_event(
            eid,
            actual_id,
            title=merged.title or "Event",
            start=merged.start,
            end=merged.end,
            calendar=merged.calendar,
            location=merged.location,
            notes=merged.notes,
        )
        if aid:
            complete_calendar_write(
                aid,
                event_id=eid,
                outcome_message=outcome.message,
                action="update_event",
            )
        record_write(chat_id, "calendar_update", event_id=actual_id, old_event_id=eid,
                     title=merged.title or "Event", before=before, approval_id=aid)
    elif aid:
        abandon_calendar_write(aid)
    return outcome.message


def reserve_calendar_update_approval(approval_id: str, event_id: str) -> None:
    """Bind the approved event id before execution (updates only)."""
    from hearth_nb.calendar_write_idempotency import reserve_calendar_write_approval

    aid = str(approval_id or "").strip()
    eid = str(event_id or "").strip()
    if not aid or not eid:
        return
    reserve_calendar_write_approval(
        aid,
        action="update_event",
        bound_event_id=eid,
    )


def abandon_calendar_approval_reservation(action_type: str, approval_id: str) -> None:
    if action_type not in {"create_event", "update_event"}:
        return
    aid = str(approval_id or "").strip()
    if aid:
        abandon_calendar_write(aid)


def calendar_write_tools_offered() -> bool:
    return nb_calendar_write_enabled()
