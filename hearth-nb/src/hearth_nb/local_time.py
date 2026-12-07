"""Local civil-time answers with zoneinfo (ported from hearth_daemon.everyday HEA-79, timezone slice only)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_ZONE_ALIASES: tuple[tuple[str, str], ...] = tuple(
    sorted(
        (
            ("pacific time", "America/Los_Angeles"),
            ("pacific", "America/Los_Angeles"),
            ("pt", "America/Los_Angeles"),
            ("pst", "America/Los_Angeles"),
            ("pdt", "America/Los_Angeles"),
            ("los angeles", "America/Los_Angeles"),
            ("mountain time", "America/Denver"),
            ("mountain", "America/Denver"),
            ("mt", "America/Denver"),
            ("mst", "America/Denver"),
            ("mdt", "America/Denver"),
            ("denver", "America/Denver"),
            ("central time", "America/Chicago"),
            ("central", "America/Chicago"),
            ("ct", "America/Chicago"),
            ("cdt", "America/Chicago"),
            ("chicago", "America/Chicago"),
            ("eastern time", "America/New_York"),
            ("eastern", "America/New_York"),
            ("et", "America/New_York"),
            ("est", "America/New_York"),
            ("edt", "America/New_York"),
            ("new york", "America/New_York"),
            ("nyc", "America/New_York"),
            ("london", "Europe/London"),
            ("uk", "Europe/London"),
            ("britain", "Europe/London"),
            ("england", "Europe/London"),
            ("paris", "Europe/Paris"),
            ("berlin", "Europe/Berlin"),
            ("tokyo", "Asia/Tokyo"),
            ("japan", "Asia/Tokyo"),
            ("sydney", "Australia/Sydney"),
            ("melbourne", "Australia/Melbourne"),
            ("auckland", "Pacific/Auckland"),
            ("dubai", "Asia/Dubai"),
            ("singapore", "Asia/Singapore"),
            ("hong kong", "Asia/Hong_Kong"),
            ("shanghai", "Asia/Shanghai"),
            ("beijing", "Asia/Shanghai"),
            ("china", "Asia/Shanghai"),
            ("seoul", "Asia/Seoul"),
            ("korea", "Asia/Seoul"),
            ("mumbai", "Asia/Kolkata"),
            ("kolkata", "Asia/Kolkata"),
            ("india", "Asia/Kolkata"),
            ("utc", "UTC"),
            ("gmt", "UTC"),
            ("hawaii", "Pacific/Honolulu"),
            ("hst", "Pacific/Honolulu"),
            ("alaska", "America/Anchorage"),
        ),
        key=lambda item: len(item[0]),
        reverse=True,
    )
)
_AMBIGUOUS_ZONES = {
    "ist": "IST can mean Asia/Kolkata (India), Asia/Jerusalem (Israel), or Europe/Dublin (Ireland).",
    "cst": "CST can mean America/Chicago (US Central) or Asia/Shanghai (China).",
    "bst": "BST can mean Europe/London (British Summer Time) or Asia/Dhaka (Bangladesh).",
}
_CURRENT_TIME = re.compile(
    r"^\s*(?:what(?:'s| is) the time|what time is it)(?: right now| now)?"
    r"(?:\s+in\s+(?P<zone>.+?))?\s*\??\s*$",
    re.IGNORECASE,
)
_TIME_IN = re.compile(
    r"^\s*(?:what(?:'s| is) the )?time\s+in\s+(?P<zone>.+?)\s*\??\s*$",
    re.IGNORECASE,
)

_MONTH_NAMES = (
    "",
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


@dataclass(frozen=True)
class LocalTimeResult:
    reply: str
    ok: bool
    reason: str = "ok"


def _format_civil(day: date) -> str:
    return f"{day.day} {_MONTH_NAMES[day.month]} {day.year}"


def _zone_key(zone: ZoneInfo) -> str:
    return getattr(zone, "key", None) or str(zone)


def _boundary(text: str, end: int) -> bool:
    return end >= len(text) or not text[end].isalpha()


def _fail(reason: str, user_message: str) -> LocalTimeResult:
    text = user_message.strip()
    if not text.endswith((".", "?")):
        text += "."
    return LocalTimeResult(reply=text, ok=False, reason=reason)


def resolve_zone_label(label: str) -> ZoneInfo | LocalTimeResult | None:
    text = label.strip().rstrip("?.!").strip()
    if not text or len(text) > 80:
        return None
    lowered = text.lower()
    if lowered in _AMBIGUOUS_ZONES and _boundary(lowered, len(lowered)):
        return _fail(
            "ambiguous_zone",
            f"{_AMBIGUOUS_ZONES[lowered]} Which time zone did you mean?",
        )
    for alias, iana in _ZONE_ALIASES:
        if lowered == alias or (
            lowered.startswith(alias) and _boundary(lowered, len(alias)) and lowered[len(alias) :].strip() == ""
        ):
            try:
                return ZoneInfo(iana)
            except ZoneInfoNotFoundError:
                return None
    if re.fullmatch(r"[A-Za-z]+(?:/[A-Za-z0-9_+\-]+)+", text):
        try:
            return ZoneInfo(text)
        except ZoneInfoNotFoundError:
            return None
    return None


def _parse_zone_phrase(text: str) -> ZoneInfo | LocalTimeResult | None:
    parsed = resolve_zone_label(text)
    if isinstance(parsed, LocalTimeResult):
        return parsed
    return parsed


def system_local_zone() -> ZoneInfo:
    tzinfo = datetime.now().astimezone().tzinfo
    key = getattr(tzinfo, "key", None)
    if isinstance(key, str):
        try:
            return ZoneInfo(key)
        except ZoneInfoNotFoundError:
            pass
    return ZoneInfo("UTC")


def _format_offset(delta: timedelta | None) -> str:
    total = int((delta or timedelta(0)).total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    hours, rem = divmod(total, 3600)
    minutes = rem // 60
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def _format_clock(moment: datetime) -> str:
    hour = moment.hour % 12 or 12
    suffix = "AM" if moment.hour < 12 else "PM"
    return f"{hour}:{moment.minute:02d} {suffix}"


def _format_zoned(moment: datetime) -> str:
    name = _zone_key(moment.tzinfo) if isinstance(moment.tzinfo, ZoneInfo) else str(moment.tzinfo)
    abbrev = moment.tzname() or ""
    offset = _format_offset(moment.utcoffset())
    detail = f"{abbrev}, {offset}" if abbrev else offset
    return f"{_format_clock(moment)} {name} ({detail})"


def try_local_time_reply(text: str, *, now: datetime | None = None) -> LocalTimeResult | None:
    """Return a local-time reply when the message asks for civil time (no network)."""
    stripped = text.strip()
    if not stripped:
        return None
    if now is None:
        now = datetime.now(system_local_zone())
    if now.tzinfo is None or not isinstance(now.tzinfo, ZoneInfo):
        now = now.replace(tzinfo=ZoneInfo("UTC"))

    match = _CURRENT_TIME.match(stripped) or _TIME_IN.match(stripped)
    if match is None:
        return None

    zone_text = (match.group("zone") or "").strip()
    if not zone_text:
        zone = now.tzinfo if isinstance(now.tzinfo, ZoneInfo) else system_local_zone()
    else:
        parsed = _parse_zone_phrase(zone_text)
        if isinstance(parsed, LocalTimeResult):
            return parsed
        if not isinstance(parsed, ZoneInfo):
            return _fail("unknown_zone", f"I can't compute that. I don't know the time zone {zone_text!r}.")
        zone = parsed
    moment = now.astimezone(zone)
    reply = (
        f"It is {_format_zoned(moment)} on {moment.strftime('%A')}, {_format_civil(moment.date())}."
    )
    return LocalTimeResult(reply=reply, ok=True)