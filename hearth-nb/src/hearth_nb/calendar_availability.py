"""Find gaps in busy calendar intervals within the user's working hours."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta
from fractions import Fraction
from math import ceil

from hearth_nb.calendar_read import (
    _RE_CLOCK_AT,
    _RE_CLOCK_BARE,
    _RE_NAMED_MONTH_DAY,
    _RE_NEXT_MONTH,
    _RE_NEXT_WEEK,
    _RE_SLASH_DATE,
    _RE_THE_ORDINAL,
    _RE_THIS_WEEK,
    _WD,
    _parse_clock_window,
    CalendarEvent,
    parse_calendar_query,
)
from hearth_nb.flags import flag_env_value

_LEAD = (
    r"^\s*(?:(?:ok(?:ay)?|hey|hi|so|hearth)[,!\s]+)*(?:please\s+)?"
    r"(?:(?:can|could|would|will)\s+you\s+|(?:i\s+(?:want|need|would\s+like)|i'd\s+like)\s+(?:you\s+)?to\s+|"
    r"(?:let's|help\s+me)\s+)?(?:please\s+)?"
)
_NUMBER = r"\d+(?:\.\d+)?|\.\d+|an?\b|one|two|three|four|five|six|seven|eight|half(?:\s+an?)?"
_AND_HALF = r"and\s+(?:a\s+)?half\b"
_DURATION = (
    rf"(?<![\w.])(?P<amount>{_NUMBER})(?:\s+(?P<half_amount>{_AND_HALF}))?[ -]*(?:(?P<hours>hours?|hrs?)\b"
    rf"(?:(?:\s*,\s*|\s+)(?:and\s+)?(?P<extra_minutes>{_NUMBER})[ -]*(?:minutes?|mins?)\b"
    rf"|(?:\s*,\s*|\s+)(?P<half_hour>{_AND_HALF}))?"
    r"|(?:minutes?|mins?)\b)"
)
_REQUEST = re.compile(
    _LEAD + rf"(?:when\s+(?:am\s+i|(?:will|would)\s+i\s+be)\s+(?:free|available)\b"
    r"|(?:am\s+i\s+free|do\s+i\s+have\s+(?:any\s+)?free\s+time)\b"
    r"|(?:find|show|suggest|propose)\s+(?:me\s+)?"
    rf"(?:(?P<duration>(?:an?\s+(?=\d))?{_DURATION})(?:\s+(?:free\s+)?(?:slot|window)\b)?"
    r"|(?:any\s+|some\s+|an?\s+)?"
    r"(?:(?:free|open|available)\s+(?:times?|slots?|windows?)|slot|time(?=\s+for\b))))",
    re.I,
)
_LENGTH = re.compile(_DURATION, re.I)
_BOOK_SLOT = re.compile(
    r"(?:\s*,\s*|\s+)and\s+(?:then\s+)?(?:(?:book|schedule)\s+it(?:\s+on\s+my\s+calendar)?"
    r"|put\s+it\s+on\s+my\s+calendar)(?:,?\s+please)?[.!?\s]*$",
    re.I,
)
_WEEKEND = re.compile(r"\b(this|next)\s+weekend\b", re.I)
_DAY = re.compile(
    r"\b(?P<day_after_tomorrow>(?:the\s+)?day\s+after\s+tomorrow)\b|"
    rf"{_WEEKEND.pattern}|"
    r"\b(?:today|tomorrow|tonight|(?:next\s+|this\s+)?(?:" + "|".join(_WD) + r"))\b|"
    + "|".join(p.pattern for p in (
        _RE_NEXT_WEEK, _RE_THIS_WEEK, _RE_NEXT_MONTH, _RE_NAMED_MONTH_DAY, _RE_SLASH_DATE, _RE_THE_ORDINAL,
    ))
    + r"|\b\d{4}-\d{2}-\d{2}\b",
    re.I,
)
_PARTS = {"morning": (0, 12), "afternoon": (12, 17), "evening": (17, 21), "night": (21, 24)}
_PART = re.compile(r"\b(" + "|".join(_PARTS) + r")\b", re.I)
_POLITE = r"(?:please|if\s+(?:possible|you\s+(?:can|could)))"
_SUFFIX_SEPARATOR = r"[\s,.!?;:…]"
_IF_YOU_HAVE_TIME = re.compile(
    rf"[\s,]+if\s+you\s+have\s+time(?:{_SUFFIX_SEPARATOR}+(?:thanks|{_POLITE}))*{_SUFFIX_SEPARATOR}*$",
    re.I,
)
_OF_THE_PART = re.compile(
    rf"the\s+{_PART.pattern}(?=\s*(?:[,.!?]|$)|\s+(?:(?:on|at|{_POLITE})\b|{_DAY.pattern}))",
    re.I,
)
_EXPLICIT_PART = re.compile(rf"\b(?:in|during)\s+the\s+{_PART.pattern}", re.I)
_CLOCK_24 = re.compile(r"(?<![\w:])(?:[01]?\d|2[0-3]):[0-5]\d(?![\w:])")
_EXPLICIT_TIMING = re.compile(rf"{_EXPLICIT_PART.pattern}|{_RE_CLOCK_AT.pattern}|\bat\s+{_CLOCK_24.pattern}", re.I)
_WEEKEND_TIMING_END = re.compile(
    rf"(?:\s+{_PART.pattern})?(?=\s*(?:[,.!?]|$)|\s+(?:{_POLITE}\b|{_EXPLICIT_TIMING.pattern}))", re.I,
)
# A part of day starts the timing phrase when it is explicit, leads into a date, or ends the request.
_TIMING = re.compile(
    rf"(?:\bon\s+)?(?:{_PART.pattern}(?:\s*,\s*|\s+)(?:(?:on|of)\s+)?)?(?:{_DAY.pattern})"
    rf"|{_EXPLICIT_TIMING.pattern}|{_PART.pattern}(?=(?:[\s,]+(?:please|if possible))?[\s,.!?]*$)", re.I,
)
_WEEKDAY = re.compile(r"\b(?:" + "|".join(_WD) + r")\b", re.I)
_BOOKING_CLOCK = rf"(?:\bat\s+)?(?:{_RE_CLOCK_BARE.pattern}\.?|{_CLOCK_24.pattern}|\b(?:noon|midnight)\b)"
_DATE_UNIT = r"(?:day|week|weekend|month|year|fortnight)s?"
# Start the timing phrase before relative qualifiers so they cannot disappear into the title.
# These are phrase boundaries. Only _BOOKING_WHEN decides which dates are accepted.
_BOOKING_TIMING = re.compile(
    rf"(?:\b(?:{_DATE_UNIT}|last|coming|following|preceding|previous|upcoming|"
    r"early|late|earlier|later|by|from|not|first|second|third|fourth|fifth)[\s,]+)?"
    rf"(?:{_TIMING.pattern}|{_BOOKING_CLOCK})"
    rf"|(?<!\w)(?:{_NUMBER}|the|another)\s+{_DATE_UNIT}\b"
    r"|\b(?:before|after|until|starting|yesterday)\b",
    re.I,
)
_BOOKING_WEEK = rf"(?:{_RE_THIS_WEEK.pattern}|{_RE_NEXT_WEEK.pattern})"
_BOOKING_PART = rf"(?:{_EXPLICIT_PART.pattern}|{_PART.pattern})"
_BOOKING_WHEN = re.compile(
    rf"(?:(?:{_BOOKING_PART}|{_BOOKING_CLOCK})[\s,]+)?(?:(?:on|of)\s+)?"
    rf"(?:{_WEEKDAY.pattern}\s+(?:of\s+)?{_BOOKING_WEEK}"
    rf"|{_BOOKING_WEEK}\s+(?:on\s+)?{_WEEKDAY.pattern}|{_DAY.pattern})"
    rf"(?:[\s,]+{_BOOKING_PART})?(?:[\s,]+{_BOOKING_CLOCK})?(?:[\s,]+{_POLITE})?",
    re.I,
)
_PURPOSE_START = re.compile(rf"\s+for\s+|{_DURATION}(?P<of>\s+of\s+)", re.I)
_HOURS = r"(?P<{side}_hour>\d{{1,2}})(?::(?P<{side}_minute>[0-5]\d))?\s*(?P<{side}_period>am|pm)?"
_WORKING_HOURS = re.compile(
    rf"(?:from\s+)?{_HOURS.format(side='start')}\s*(?:[-–—]|to)\s*{_HOURS.format(side='end')}", re.I
)
_DEFAULT_HOURS = (time(9), time(17))
_WORD_NUMBERS = dict(zip("one two three four five six seven eight".split(), range(1, 9)))


@dataclass(frozen=True)
class AvailabilityRequest:
    when: str
    minutes: int | None
    purpose: str = ""
    clock: tuple[int, int, str] | None = None

    @property
    def minimum_minutes(self) -> int:
        if self.minutes is not None:
            return self.minutes
        return 60 if self.purpose or self.clock else 1

    @property
    def part_of_day(self) -> str | None:
        part = _EXPLICIT_PART.search(self.when) or _PART.search(self.when)
        return part[1].lower() if part else None

    @property
    def weekend(self) -> str | None:
        match = _WEEKEND.search(self.when)
        return f"{match[1].lower()} weekend" if match else None


def _duration_number(amount: str) -> Fraction:
    amount = amount.lower()
    if amount[0].isdecimal() or amount.startswith("."):
        return Fraction(amount)
    return Fraction(1, 2) if amount.startswith("half") else Fraction(_WORD_NUMBERS.get(amount, 1))


def availability_request(text: str, *, booking: bool = False) -> AvailabilityRequest | None:
    if not flag_env_value("HEARTH_NB_CALENDAR_FREE_TIME_ENABLED") or not (match := _REQUEST.match(text)):
        return None
    rest = _IF_YOU_HAVE_TIME.sub("", text[match.end():])
    if re.match(r"\s+of\b", rest, re.I):
        return None
    purpose = ""
    for marker in _PURPOSE_START.finditer(rest):
        tail = rest[marker.end():]
        if not marker["of"] and _LENGTH.match(tail):
            continue
        if marker["of"] and _OF_THE_PART.match(tail):
            continue
        # Keep the duration when "of" introduces its purpose.
        prefix = rest[:marker.start("of" if marker["of"] else 0)]
        if booking:
            timing = _BOOKING_TIMING.search(tail)
        else:
            timing = (_EXPLICIT_TIMING if _DAY.search(prefix) else _TIMING).search(tail)
        while (
            not booking and timing and (weekend := _WEEKEND.fullmatch(timing[0])) and weekend[1].lower() == "next"
            and not _WEEKEND_TIMING_END.match(tail, timing.end())
        ):
            # Bare "next weekend" can modify a purpose, as in "next weekend planning".
            timing = _TIMING.search(tail, timing.end())
        purpose = tail[:timing.start()] if timing else tail
        rest = prefix + (" " + tail[timing.start():] if timing else "")
        break
    clock = _parse_clock_window(rest.lower())
    if clock is None and (clock_24 := _CLOCK_24.search(rest)):
        hour, minute = map(int, clock_24[0].split(":"))
        clock = hour, minute, f"at {clock_24[0]}"
    length = match if match["duration"] else _LENGTH.search(rest)
    minutes = None
    if length:
        amount = _duration_number(length["amount"])
        if length["half_amount"]:
            amount += Fraction(1, 2)
        if length["hours"]:
            amount *= 60
        if length["extra_minutes"]:
            amount += _duration_number(length["extra_minutes"])
        if length["half_hour"]:
            amount += 30
        minutes = ceil(amount)
    return AvailabilityRequest(rest, minutes, purpose.strip(" ,.!?"), clock)


def booking_availability_request(text: str) -> AvailabilityRequest | None:
    """Recognize an availability search with an explicit instruction to book the result."""
    if not flag_env_value("HEARTH_NB_CALENDAR_FREE_SLOT_BOOKING_ENABLED"):
        return None
    if not (booking := _BOOK_SLOT.search(text)):
        return None
    request = availability_request(text[:booking.start()], booking=True)
    if request is None:
        return None
    return replace(request, minutes=60 if request.minutes is None else request.minutes)


def working_hours(value: str) -> tuple[time, time]:
    match = _WORKING_HOURS.fullmatch(value.strip())
    if not match:
        return _DEFAULT_HOURS
    hours = []
    for side in ("start", "end"):
        hour = int(match[f"{side}_hour"])
        period = match[f"{side}_period"]
        if hour > 23 or (period and not 1 <= hour <= 12):
            return _DEFAULT_HOURS
        if period:
            hour = hour % 12 + (12 if period.lower() == "pm" else 0)
        hours.append(time(hour, int(match[f"{side}_minute"] or 0)))
    start, end = hours
    if start >= end and 0 < end.hour < 12 and not match["end_period"]:
        end = end.replace(hour=end.hour + 12)
    if (
        match["end_period"] and not match["start_period"] and match["start_minute"] is None
        and start.hour < 12 and start.hour + 12 < end.hour
    ):
        start = start.replace(hour=start.hour + 12)
    return (start, end) if start < end else _DEFAULT_HOURS


Slot = tuple[datetime, datetime]


def availability_windows(
    request: AvailabilityRequest, hours: tuple[time, time], now: datetime, *, require_date: bool = False,
) -> list[Slot]:
    tz = now.tzinfo
    when = request.when
    if require_date:
        when = " ".join(when.strip(" ,.!?").split())
        if duration := _LENGTH.search(when):
            before, after = when[:duration.start()].rstrip(), when[duration.end():].lstrip(" ,")
            if before.lower() in {"", "for"}:
                when = after
            elif before.lower().endswith(" for") and not after:
                when = before[:-4].rstrip(" ,")
        if not _BOOKING_WHEN.fullmatch(when):
            raise ValueError("Unrecognized calendar date")
    day_match = _DAY.search(when)
    weekend = request.weekend
    week = _RE_NEXT_WEEK.search(when) or _RE_THIS_WEEK.search(when)
    day_text = day_match[0] if day_match else "today"
    if weekend:
        day = now.date() + timedelta(days=5 - now.weekday())
        if weekend == "next weekend":
            day += timedelta(days=7)
        last = day + timedelta(days=1)
    elif day_match and day_match["day_after_tomorrow"]:
        day = last = now.date() + timedelta(days=2)
    else:
        try:
            day = last = datetime.fromisoformat(day_text).date()
        except ValueError:
            query = parse_calendar_query(day_text, tz_name=str(tz), reference_utc=now)
            if query.label == "today" and day_text.lower() not in {"today", "tonight"}:
                raise ValueError("Unrecognized calendar date")
            day, last = query.start_local.date(), query.end_local.date()
            if day_text.lower().startswith("next ") and day == last == now.date():
                day = last = day + timedelta(days=7)
    if not weekend and week and (weekday := _WEEKDAY.search(when)):
        monday = now.date() - timedelta(days=now.weekday())
        day = last = monday + timedelta(days=(7 if week[0].lower() == "next week" else 0) + _WD[weekday[0].lower()])
    bounds = (0, 24)
    if part := request.part_of_day:
        bounds = _PARTS[part]
    elif day_text.lower() == "tonight":
        bounds = (17, 24)
    elif not request.clock and re.search(r"\blunch\b", request.purpose, re.I):
        bounds = (11, 14)
    now = now.astimezone(UTC)
    if now.second or now.microsecond:
        now = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    windows = []
    for offset in range((last - day).days + 1):
        current = day + timedelta(days=offset)
        midnight = datetime.combine(current, time.min, tzinfo=tz)
        start = max(datetime.combine(current, hours[0], tzinfo=tz), midnight + timedelta(hours=bounds[0]))
        end = min(datetime.combine(current, hours[1], tzinfo=tz), midnight + timedelta(hours=bounds[1]))
        start, end = max(start.astimezone(UTC), now), end.astimezone(UTC)
        if request.clock:
            hour, minute, _ = request.clock
            if minute > 59:
                continue
            requested_time = time(hour, minute)
            clock_start = datetime.combine(current, requested_time, tzinfo=tz).astimezone(UTC)
            clock_end = clock_start + timedelta(minutes=request.minimum_minutes)
            if clock_start < start or clock_end > end or clock_start.astimezone(tz).time() != requested_time:
                continue
            start, end = clock_start, clock_end
        if start < end:
            windows.append((start.astimezone(tz), end.astimezone(tz)))
    return windows


def find_free_slots(windows: list[Slot], events: tuple[CalendarEvent, ...], minutes: int) -> list[Slot]:
    busy = sorted(
        (event.start_local.astimezone(UTC), event.end_local.astimezone(UTC))
        for event in events if event.busy
    )
    duration = timedelta(minutes=minutes)
    slots = []
    for start, end in windows:
        cursor, limit = start.astimezone(UTC), end.astimezone(UTC)
        for busy_start, busy_end in busy:
            if busy_start >= limit:
                break
            if busy_end <= cursor or busy_end <= busy_start:
                continue
            if busy_start - cursor >= duration:
                slots.append((cursor.astimezone(start.tzinfo), busy_start.astimezone(start.tzinfo)))
            cursor = max(cursor, busy_end)
        if limit - cursor >= duration:
            slots.append((cursor.astimezone(start.tzinfo), end))
    return slots


def first_bookable_slot(slots: list[Slot], minutes: int, *, reference: datetime) -> Slot | None:
    """Find the earliest minute within a free gap that passes write-time validation."""
    from hearth_nb.calendar_write import CalendarWriteClarify, CalendarWriteValidationError, validate_event_time_range

    duration = timedelta(minutes=minutes)
    step = timedelta(minutes=1)
    for start, limit in slots:
        start_utc = start.astimezone(UTC)
        if start_utc.second or start_utc.microsecond:
            start_utc = start_utc.replace(second=0, microsecond=0) + step
        latest_start = limit.astimezone(UTC) - duration
        while start_utc <= latest_start:
            candidate = start_utc.astimezone(start.tzinfo), (start_utc + duration).astimezone(start.tzinfo)
            try:
                validate_event_time_range(*candidate, reference=reference)
            except (CalendarWriteClarify, CalendarWriteValidationError):
                start_utc += step
            else:
                return candidate
    return None
