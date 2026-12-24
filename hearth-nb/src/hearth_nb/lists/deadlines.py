"""HEA-439 named-list deadline and completion requests."""

import re
import sqlite3
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from hearth_nb.calendar_read import _MONTHS, _RE_NAMED_MONTH_DAY, _next_calendar_date, _next_week_range, _this_week_range
from hearth_nb.calendar_write import _parse_clock
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.everyday import EverydayResult, _localize, _parse_iso, _parse_slash, _parse_weekday
from hearth_nb.lists.runtime import get_lists_store, list_deadlines_enabled
from hearth_nb.reminders.runtime import default_user_timezone, get_reminder_service
from hearth_nb.reply_sanitize import fold_typographic_apostrophes

_LIST = r"(?:my |the |our )?(?P<list_name>[^!?;\n]+?) list"
_ADD_LIST = r"(?:my |the |our )?(?P<list_name>to[ -]?dos|[^!?;\n]+? list)"
_SCOPE = rf"(?: (?:on|in|from) {_LIST})?"
_ITEM = r"(?P<item>[^!?;\n]+?)"
_WHEN = r"(?P<when>[^!?;\n]+?)"
_ADD_CLAUSE = re.compile(r" (?:due(?: on| by)?|by)(?= )", re.I)
# Keep the two delimiter styles distinct so straight quotes can appear inside curly quotes.
_QUOTED_ITEM_SPAN = re.compile(r'"(?:\\.|[^"\\])*"|“(?:\\.|[^”\\])*”')
_REQUESTS = {
    "set": (rf"set (?:the )?due date for {_ITEM}{_SCOPE} to {_WHEN}",
            rf"(?:set|make|mark) {_ITEM}{_SCOPE} due(?: on| by)? {_WHEN}"),
    "check": (rf"check off {_ITEM}{_SCOPE}", rf"check {_ITEM} off(?: (?:on |of )?{_LIST})?",
              rf"mark {_ITEM}{_SCOPE} (?:as )?(?:done|checked)", rf"mark {_ITEM} (?:as )?(?:done|checked){_SCOPE}"),
    "due": (rf"(?:what(?:'s| is)|what (?:list )?items are|show(?: me)? (?:items )?)\s*due (?:on )?{_WHEN}",),
}
_REMINDER = re.compile(r",?\s+(?:and\s+)?remind\s+me(?:\s+|$)", re.I)
_BEFORE = re.compile(r"(\d+|an?|one) (minute|hour|day)s? before(?: (?:it's due|the due time))?", re.I)
_CLOCK = re.compile(r"(?:0?[1-9]|1[0-2])(?::[0-5]\d)?\s*[ap]\.?m\.?|(?:[01]?\d|2[0-3]):[0-5]\d|noon|midnight", re.I)
_NAMED_DATE = re.compile(_RE_NAMED_MONTH_DAY.pattern + r"(?:,? (\d{4}))?", re.I)
_AT = re.compile(r"(?:(.*?)\s+)?at\s+(.+)", re.I)

class _UnrecognizedDate(ValueError):
    """The phrase has no supported date syntax."""

def mask_list_quotes(text: str) -> str:
    """Hide paired double quotes and their contents, preserving character offsets."""
    return _QUOTED_ITEM_SPAN.sub(lambda span: "#" * len(span[0]), text)


def parse_request(text: str) -> tuple[str, dict[str, str | None]] | None:
    if not list_deadlines_enabled():
        return None
    original = text.strip().rstrip(".!?")
    cleaned = fold_typographic_apostrophes(original)
    if re.match(r"(?:please )?add ", cleaned, re.I):
        masked = mask_list_quotes(original)
        for before, after in ((rf"add {_ITEM} to {_ADD_LIST},?", _WHEN), (rf"add {_ITEM}", rf"{_WHEN} to {_ADD_LIST}")):
            for clause in _ADD_CLAUSE.finditer(masked):
                offset = clause.end() + 1
                prefix = re.fullmatch(rf"(?:please )?{before}", masked[:clause.start()], re.I)
                suffix = re.fullmatch(after, masked[offset:], re.I)
                if not (prefix and suffix):
                    continue
                start, end = suffix.span("when")
                when = cleaned[offset + start:offset + end]
                if _recognizes_deadline(when):
                    list_match, list_offset = (prefix, 0) if "list_name" in prefix.re.groupindex else (suffix, offset)
                    start, end = list_match.span("list_name")
                    list_name = cleaned[list_offset + start:list_offset + end]
                    if list_name.lower().endswith(" list"):
                        list_name = list_name[:-5]
                    start, end = prefix.span("item")
                    return "add", {"item": original[start:end], "list_name": list_name, "when": when}
    for kind, patterns in _REQUESTS.items():
        for pattern in patterns:
            if match := re.fullmatch(rf"(?:please )?{pattern}", cleaned, re.I):
                return kind, match.groupdict()
    return None

def _day(phrase: str, now: datetime) -> date:
    phrase = phrase.lower().strip()
    if phrase in {"today", "tomorrow"}:
        return now.date() + timedelta(days=phrase == "tomorrow")
    if named := _NAMED_DATE.fullmatch(phrase):
        month_text, day_text, year = named.groups()
        month, day = _MONTHS[month_text], int(day_text)
        parsed = date(int(year), month, day) if year else _next_calendar_date(month, day, now.date())
    else:
        parsed = _parse_iso(phrase) or _parse_weekday(phrase, now.date()) or _parse_slash(phrase, now)
    if parsed is None or isinstance(parsed, EverydayResult):
        raise ValueError(parsed.reply) if parsed else _UnrecognizedDate("Which date did you mean?")
    return parsed if isinstance(parsed, date) else parsed[0]

def _when(phrase: str, now: datetime, *, default_day: date | None = None) -> date | datetime:
    if match := _AT.fullmatch(phrase.strip()):
        day_text, clock = match.groups()
        if not _CLOCK.fullmatch(clock):
            raise ValueError("What time did you mean? Please include AM or PM, or use a 24-hour time.")
        wall = time(*parsed) if (parsed := _parse_clock(clock)) else time.fromisoformat(clock.zfill(5))
        day = _day(day_text, now) if day_text else (default_day or now.date())
        iso = datetime.combine(day, wall)
    elif re.match(r"\d{4}-\d{2}-\d{2}[Tt ]", phrase.strip()):
        iso = datetime.fromisoformat(phrase.strip())
    else:
        return _day(phrase, now)
    if iso.tzinfo:
        return iso.astimezone(now.tzinfo)
    resolved = _localize(iso, now.tzinfo)
    if isinstance(resolved, EverydayResult):
        raise ValueError(resolved.reply)
    return resolved

def _recognizes_deadline(phrase: str) -> bool:
    due = _REMINDER.split(phrase, maxsplit=1)[0].strip()
    if (timed := _AT.fullmatch(due)) and not timed[1]:
        return bool(_CLOCK.fullmatch(timed[2]) or re.fullmatch(r"\d{1,2}(?::\d{2})?", timed[2]))
    try:
        _when(timed[1] if timed else due, datetime.now(UTC))
    except (ValueError, OverflowError) as exc:
        return not isinstance(exc, _UnrecognizedDate)  # A recognized date can still need clarification.
    return True

def _remind_at(phrase: str, due: date | datetime, latest: datetime, now: datetime) -> datetime:
    at_due = phrase.lower() in {"when it's due", "at the due time", "at the deadline"}
    if at_due and isinstance(due, datetime):
        return latest
    if (before := _BEFORE.fullmatch(phrase)) and isinstance(due, datetime):
        amount, unit = before.groups()
        return latest - timedelta(**{unit.lower() + "s": int(amount) if amount.isdecimal() else 1})
    if phrase and not before and not at_due:
        when = _when(re.sub(r"^on\s+", "", phrase, flags=re.I), now, default_day=latest.astimezone(now.tzinfo).date())
        if isinstance(when, datetime):
            return when.astimezone(UTC)
    raise ValueError("What date and time should I remind you?")

def _format_due(due: date | datetime) -> str:
    return due.strftime("%a %b %d, %Y at %I:%M %p %Z" if isinstance(due, datetime) else "%a %b %d, %Y")

def describe_item(row: sqlite3.Row, tz: ZoneInfo) -> str:
    item = sanitize_document_text(row["item_text"])
    if not item:
        return ""
    suffix = " [done]" if row["checked_at"] else ""
    due = datetime.fromisoformat(row["due_at"]).astimezone(tz) if row["due_at"] else row["due_date"]
    due = date.fromisoformat(due) if isinstance(due, str) else due
    return item + suffix + (f" (due {_format_due(due)})" if due else "")

def _due_reply(chat_id: str, window: str, now: datetime) -> str:
    if week := {"this week": _this_week_range, "next week": _next_week_range}.get(window.lower()):
        start, end = week(now.date())
    else:
        start = end = _day(window, now)
    end += timedelta(days=1)
    utc_start, utc_end = (datetime.combine(day, time.min, now.tzinfo).astimezone(UTC) for day in (start, end))
    rows = get_lists_store().due_items(chat_id, start.isoformat(), end.isoformat(), utc_start.isoformat(), utc_end.isoformat())
    lines = [f"- {item} — {sanitize_document_text(row['list_label'])}" for row in rows
             if (item := describe_item(row, now.tzinfo))]
    return f"List items due {window}:\n" + "\n".join(lines) if lines else f"No unchecked list items are due {window}."

def deadline_reply(chat_id: str, settings: Any, kind: str, match: dict[str, str | None], *, reference: datetime | None = None) -> str:
    tz = ZoneInfo(default_user_timezone())
    now = (reference or datetime.now(UTC)).astimezone(tz)
    try:
        if kind == "due":
            return _due_reply(chat_id, match["when"] or "", now)
        name = (match["item"] or "").strip()
        if name and (name[0], name[-1]) in {('"', '"'), ('“', '”')}:
            name = name[1:-1].strip()
        if not name:
            return "Which list item did you mean?"
        if kind == "check":
            return get_lists_store().update_item(chat_id, name, match["list_name"], kind, now)
        due_text, *reminder_text = _REMINDER.split(match["when"] or "", maxsplit=1)
        due = _when(due_text, now)
        timed = isinstance(due, datetime)
        limit = (due if timed else datetime.combine(due, time.max, tz)).astimezone(UTC)
        fire_at = _remind_at(reminder_text[0], due, limit, now) if reminder_text else None
        if fire_at and fire_at > limit:
            return "The reminder needs to be at or before the deadline."
        if fire_at and fire_at <= now:
            return "What future time should I remind you?"
        result = get_lists_store().update_item(
            chat_id, name, match["list_name"], kind, now, due_date=None if timed else due.isoformat(),
            due_at=limit.isoformat() if timed else None, limit=limit, remind_at=fire_at)
    except (ValueError, OverflowError) as exc:
        return str(exc) if isinstance(exc, ValueError) else "Which date and time did you mean?"
    if isinstance(result, str):
        return result
    row, reminder = result
    reply = f"'{row['item_text']}' on {row['list_label']} is due {_format_due(due)}."
    if reminder and reminder.status == "pending":
        if service := get_reminder_service(settings, for_delivery=True):
            service._schedule(reminder)
        reply += f" Reminder set for {_format_due(fire_at.astimezone(tz))}."
    return reply
