"""Parse "every <schedule> <request>" and compute due slots (HEA-336 slice 1).

Pure functions only: no I/O, no clock reads. Callers pass ``now_ms`` so a fake
clock drives every test. Ambiguous times fail closed with a clarifying question
instead of guessing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from croniter import croniter

MAX_REQUEST_CHARS = 500

_DAYS = {
    "sunday": 0, "monday": 1, "tuesday": 2, "wednesday": 3,
    "thursday": 4, "friday": 5, "saturday": 6,
}
_DAY_NAMES = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
_PARTS = {"morning": (8, 0), "evening": (18, 0), "night": (21, 0)}

_RE = re.compile(
    r"^\s*(?:every|each)\s+"
    r"(?:(?P<day>day|weekday|weekend|"
    + "|".join(_DAYS)
    + r")s?\b)?"
    r"(?:\s*(?P<part>morning|evening|night))?"
    r"(?:\s+at\s+(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>[ap]\.?m\.?)?)?"
    r"\s*[,:\-]?\s*(?P<req>.*?)\s*$",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True)
class ParsedJob:
    cron_expr: str
    tz: str
    schedule_text: str
    request_text: str


@dataclass(frozen=True)
class ScheduleClarify:
    """The text looked like a schedule but cannot be saved as written."""

    question: str


def _clock(h: int, m: int) -> str:
    suffix = "AM" if h < 12 else "PM"
    return f"{(h % 12) or 12}:{m:02d} {suffix}"


def schedule_request_start(text: str) -> int | None:
    """Find where the request starts after a calendar-style schedule prefix."""
    match = _RE.match(text)
    return match.start("req") if match is not None and (match["day"] or match["part"]) else None


def parse_scheduled_request(text: str, tz: str) -> ParsedJob | ScheduleClarify | None:
    """Return None when ``text`` is not an "every ..." request at all."""
    match = _RE.match(text or "")
    if match is None or not (match["day"] or match["part"]):
        return None
    ZoneInfo(tz)  # fail loudly on a bad zone rather than store it
    request = match["req"].strip().strip(",:-").strip()
    if not request:
        return ScheduleClarify("What should I do each time? Say it after the schedule.")
    if len(request) > MAX_REQUEST_CHARS:
        return ScheduleClarify(f"That request is too long to save (limit {MAX_REQUEST_CHARS} characters).")

    if match["h"] is not None:
        hour, minute, ap = int(match["h"]), int(match["m"] or 0), (match["ap"] or "").lower()
        if minute > 59 or hour > 23:
            return ScheduleClarify("That time isn't valid. Try something like 8am or 17:30.")
        if ap:
            if not 1 <= hour <= 12:
                return ScheduleClarify("That time isn't valid. Try something like 8am or 17:30.")
            hour = (hour % 12) + (12 if ap.startswith("p") else 0)
        elif 1 <= hour <= 6 or hour == 12:
            return ScheduleClarify(f"Do you mean {hour} AM or {hour} PM?")
    elif match["part"]:
        hour, minute = _PARTS[match["part"].lower()]
    else:
        return ScheduleClarify("What time of day? For example, every weekday at 8am.")

    day = (match["day"] or "day").lower()
    if day == "day":
        dow, label = "*", "Every day"
    elif day == "weekday":
        dow, label = "1-5", "Every weekday"
    elif day == "weekend":
        dow, label = "0,6", "Every weekend day"
    else:
        dow, label = str(_DAYS[day]), f"Every {_DAY_NAMES[_DAYS[day]]}"
    return ParsedJob(
        cron_expr=f"{minute} {hour} * * {dow}",
        tz=tz,
        schedule_text=f"{label} at {_clock(hour, minute)}",
        request_text=request,
    )


def due_slot_ms(
    cron_expr: str,
    tz: str,
    *,
    created_at_ms: int,
    last_fired_slot_ms: int | None,
    now_ms: int,
) -> int | None:
    """Latest slot at or before ``now`` that has not fired yet, else None.

    Returning only the latest slot is what makes a long sleep fire once, not
    once per missed slot. Slots before the job existed never fire.
    """
    zone = ZoneInfo(tz)
    start = datetime.fromtimestamp(now_ms / 1000, tz=zone) + timedelta(seconds=1)
    slot = croniter(cron_expr, start).get_prev(datetime)
    slot_ms = int(slot.timestamp() * 1000)
    baseline = max(created_at_ms, last_fired_slot_ms if last_fired_slot_ms is not None else created_at_ms)
    return slot_ms if slot_ms > baseline else None
