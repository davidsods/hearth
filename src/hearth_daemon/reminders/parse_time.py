"""Natural-language due times in the user's IANA timezone (HEA-48)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

_AMBIGUOUS = frozenset(
    {
        "later",
        "sometime",
        "soon",
        "when you can",
        "eventually",
    }
)


@dataclass(frozen=True)
class ParsedDue:
    due_at_utc: datetime
    display_local: str
    used_fallback_parser: bool = False


def is_ambiguous_time_phrase(text: str) -> bool:
    lowered = text.lower()
    return any(re.search(rf"\b{re.escape(word)}\b", lowered) for word in _AMBIGUOUS)


def parse_iso_datetime(due_iso: str, *, tz_name: str) -> ParsedDue | None:
    """Parse model-supplied ISO-8601; return None if invalid."""
    raw = due_iso.strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        else:
            dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        try:
            dt = dt.replace(tzinfo=ZoneInfo(tz_name))
        except Exception:
            dt = dt.replace(tzinfo=timezone.utc)
    utc = dt.astimezone(timezone.utc)
    local = dt.astimezone(ZoneInfo(tz_name))
    display = local.strftime("%a %b %d, %Y at %I:%M %p %Z").replace(" 0", " ")
    return ParsedDue(due_at_utc=utc, display_local=display, used_fallback_parser=False)


def parse_with_dateparser(
    user_text: str,
    *,
    tz_name: str,
    reference_utc: datetime | None = None,
) -> ParsedDue | None:
    """BSD-3 dateparser fallback when model time is missing."""
    try:
        import dateparser
    except ImportError:
        return None
    ref = reference_utc or datetime.now(timezone.utc)
    settings = {
        "TIMEZONE": tz_name,
        "RETURN_AS_TIMEZONE_AWARE": True,
        "PREFER_DATES_FROM": "future",
    }
    parsed = dateparser.parse(user_text, settings=settings)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(tz_name))
    utc = parsed.astimezone(timezone.utc)
    local = parsed.astimezone(ZoneInfo(tz_name))
    display = local.strftime("%a %b %d, %Y at %I:%M %p %Z").replace(" 0", " ")
    return ParsedDue(due_at_utc=utc, display_local=display, used_fallback_parser=True)


def naive_today_at_hour(
    hour: int,
    *,
    tz_name: str,
    reference_utc: datetime | None = None,
) -> ParsedDue:
    """Parse 'at 5' style times in local TZ (today or tomorrow if past)."""
    ref = reference_utc or datetime.now(timezone.utc)
    tz = ZoneInfo(tz_name)
    local_now = ref.astimezone(tz)
    candidate = datetime.combine(local_now.date(), time(hour=hour), tzinfo=tz)
    if candidate <= local_now:
        candidate += timedelta(days=1)
    utc = candidate.astimezone(timezone.utc)
    display = candidate.strftime("%a %b %d, %Y at %I:%M %p %Z").replace(" 0", " ")
    return ParsedDue(due_at_utc=utc, display_local=display)


def extract_hour_from_text(text: str) -> int | None:
    m = re.search(r"\bat\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", text, re.I)
    if not m:
        m = re.search(r"\b(\d{1,2})\s*(am|pm)\b", text, re.I)
    if not m:
        return None
    hour = int(m.group(1))
    minute_group = m.group(2) if m.lastindex and m.lastindex >= 2 else None
    ampm = None
    for g in m.groups():
        if g and str(g).lower() in ("am", "pm"):
            ampm = str(g).lower()
    if ampm == "pm" and hour < 12:
        hour += 12
    if ampm == "am" and hour == 12:
        hour = 0
    if hour > 23:
        return None
    _ = minute_group
    return hour