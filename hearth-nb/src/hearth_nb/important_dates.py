"""Chat-scoped annual dates and advance reminders (HEA-234)."""

from __future__ import annotations

import calendar
import re
from collections.abc import Awaitable, Callable
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from sqlite3 import Error
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hearth_nb.contacts.runtime import find_contacts, nb_contacts_enabled
from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.flags import flag_env_value
from hearth_nb.settings import get_settings
from hearth_nb.store.db import HearthDbHandle, get_hearth_db

FLAG = "HEARTH_NB_IMPORTANT_DATES_ENABLED"
JOB_ID = "hearth-important-dates"
_NAME = r"(?P<name>[^\W\d_][\w .’'\-]{0,79}?)"
_EVENT = rf"{_NAME}['’]s (?P<kind>birthday|anniversary)"
_LEAD = r"(?P<lead>(?:a|one|[0-9]{1,2}) (?:days?|weeks?))"
_SAVE = re.compile(
    rf"(?:remember (?:that )?)?{_EVENT} (?:is |on )?"
    rf"(?P<day>[a-z]+ [0-9]{{1,2}}(?:st|nd|rd|th)?|[0-9]{{1,2}}[-/][0-9]{{1,2}})"
    rf"(?:,? (?:and )?remind me {_LEAD} (?:before|ahead of time))?[.!]?", re.I,
)
_IMPORT = re.compile(
    rf"(?:remember {_NAME}['’]s birthday from (?:my )?contacts|"
    rf"remind me {_LEAD} before (?P<contact>[^\W\d_][\w .’'\-]{{0,79}}?)['’]s birthday)"
    r"[.!]?", re.I,
)
_LIST = re.compile(
    r"(?:whose (?P<singular>birthday|anniversary) is coming up|"
    r"(?:(?P<question>what|which) |(?:list |show (?:me )?)?upcoming )"
    r"(?P<plural>birthdays|anniversaries|important dates)(?(question) are coming up))[?.]?", re.I,
)
_IDEA = re.compile(
    rf"(?P<action>suggest (?:a )?gift(?: idea)?|(?:draft|write) (?:a )?(?:message|note)) "
    rf"for {_EVENT}[?.!]?", re.I,
)
_MONTHS = {name.lower(): i for names in (calendar.month_name, calendar.month_abbr)
           for i, name in enumerate(names) if name}


def enabled() -> bool:
    return flag_env_value(FLAG)


def _month_day(raw: str) -> str:
    named = re.fullmatch(r"([a-z]+) ([0-9]{1,2})(?:st|nd|rd|th)?", raw.lower())
    if named:
        month, day = _MONTHS.get(named[1], 0), int(named[2])
    else:
        month, day = map(int, re.split("[-/]", raw))
    return date(2000, month, day).isoformat()[5:]


def _occurrence(day: str, start: date) -> date:
    month, number = map(int, day.split("-"))
    for year in range(start.year, start.year + 9):
        if number <= calendar.monthrange(year, month)[1]:
            event = date(year, month, number)
            if event >= start:
                return event
    raise ValueError("No upcoming occurrence")


def _due_ms(event: date, lead: int, tz: ZoneInfo) -> int:
    due = datetime.combine(event - timedelta(days=lead), time(9), tzinfo=tz)
    return int(due.timestamp() * 1000)


def list_upcoming_dates(
    db: HearthDbHandle, chat_id: str, today: date, *, kind: str | None = None,
) -> list[tuple[date, str, str]]:
    with db.lock:
        rows = db.conn.execute(
            "SELECT name, kind, day FROM important_dates WHERE chat_id=?", (chat_id,),
        ).fetchall()
    items = sorted((_occurrence(day, today), name, stored_kind)
                   for name, stored_kind, day in rows if kind is None or kind == stored_kind)
    return [item for item in items if (item[0] - today).days <= 30]


async def _from_contacts(name: str) -> str:
    if not nb_contacts_enabled():
        raise ValueError("Contacts lookup is disabled. Tell me the birthday to save it.")
    result = await to_thread_with_context(find_contacts, name)
    if result.permission != "granted":
        raise ValueError("I couldn't read Contacts. Check Hearth’s Contacts access or tell me the birthday.")
    if len(result.matches) > 1:
        raise ValueError("I found several Contacts matches. Please use the full name.")
    if not result.matches or not result.matches[0].birthday:
        raise ValueError("I couldn't find a birthday for that person in Contacts.")
    try:
        return _month_day(result.matches[0].birthday)
    except ValueError:
        raise ValueError("That birthday in Contacts is invalid.") from None


async def reply(
    text: str, data_dir: Path, chat_id: str, *, now: datetime | None = None,
) -> str | None:
    text = text.strip()
    if len(text) > 240 or "\n" in text or "\r" in text:
        return None
    if match := _IDEA.fullmatch(text):
        name, kind = match["name"], match["kind"].lower()
        if match["action"].lower().startswith("suggest"):
            return f"Gift idea for {name}: print a favorite photo of the two of you and frame it."
        return f"Draft message\n\nHappy {kind}, {name}! I hope you have a wonderful day. I'm thinking of you!"
    save, imported, listing = _SAVE.fullmatch(text), _IMPORT.fullmatch(text), _LIST.fullmatch(text)
    if not (save or imported or listing):
        return None

    try:
        tz = ZoneInfo(get_settings().user_timezone.strip() or "America/Los_Angeles")
        today = (now or datetime.now(timezone.utc)).astimezone(tz).date()
        db = get_hearth_db(data_dir)
        if listing:
            category = (listing["singular"] or listing["plural"]).lower()
            kind = {
                "important dates": None, "birthdays": "birthday", "anniversaries": "anniversary",
            }.get(category, category)
            items = list_upcoming_dates(db, chat_id, today, kind=kind)
            lines = [f"- {when:%b %d} · {name} ({stored_kind})" for when, name, stored_kind in items]
            heading = "Upcoming in the next 30 days" if lines else "No saved dates in the next 30 days."
            return "\n".join([heading, *lines])

        if save:
            name, kind = save["name"], save["kind"].lower()
            try:
                day = _month_day(save["day"])
            except ValueError:
                return "That isn't a valid calendar date. Please give me the month and day."
        else:
            name, kind = imported["name"] or imported["contact"], "birthday"
            with db.lock:
                existing = db.conn.execute(
                    "SELECT day FROM important_dates WHERE chat_id=? AND name_key=? AND kind='birthday'",
                    (chat_id, " ".join(name.split()).casefold()),
                ).fetchone()
            day = existing["day"] if existing and imported["contact"] else await _from_contacts(name)
        name = " ".join(name.split())
        lead_text = (save or imported)["lead"]
        lead = None
        if lead_text:
            count, unit = lead_text.lower().split()
            lead = (1 if count in {"a", "one"} else int(count)) * (7 if unit.startswith("week") else 1)
            if not 1 <= lead <= 90:
                return "Choose a reminder lead time from 1 to 90 days."
        event = _occurrence(day, today)
        due_ms = _due_ms(event, lead, tz) if lead is not None else None
        with db.lock, db.conn:
            db.conn.execute(
                """INSERT INTO important_dates (chat_id, name_key, name, kind, day, lead, tz, due_ms)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(chat_id, name_key, kind) DO UPDATE SET
                     name=excluded.name, day=excluded.day, lead=excluded.lead,
                     tz=excluded.tz, due_ms=excluded.due_ms
                   WHERE day != excluded.day OR lead IS NOT excluded.lead OR tz != excluded.tz""",
                (chat_id, name.casefold(), name, kind, day, lead, tz.key, due_ms),
            )
        saved = f"Saved {name}’s {kind} for {event:%B %d}."
        if lead is None:
            return saved
        return f"{saved} I’ll remind you here {lead} day{'s' if lead != 1 else ''} before each occurrence."
    except ZoneInfoNotFoundError:
        return "I couldn't use your configured time zone. Check it and try again."
    except ValueError as exc:
        return str(exc)
    except (Error, OSError, RuntimeError):
        return "I couldn't access important dates just now. Please try again."


async def deliver_due(
    db: HearthDbHandle, now_ms: int, deliver: Callable[[str, str], Awaitable[None]],
) -> None:
    with db.lock:
        rows = db.conn.execute(
            "SELECT * FROM important_dates WHERE due_ms <= ? ORDER BY due_ms", (now_ms,),
        ).fetchall()
    failed = 0
    for row in rows:
        tz = ZoneInfo(row["tz"])
        today = datetime.fromtimestamp(now_ms / 1000, tz).date()
        event = datetime.fromtimestamp(row["due_ms"] / 1000, tz).date() + timedelta(days=row["lead"])
        next_event = _occurrence(row["day"], max(today, event + timedelta(days=1)))
        # Deliver first; advance the schedule only after success. A failed
        # delivery leaves due_ms untouched so the next tick retries, bounded by
        # the catch-up window (event >= today). Once the event date has passed
        # the missed reminder is skipped and the schedule advances.
        if event >= today:
            body = f"Reminder: {row['name']}’s {row['kind']} is {event:%B %d}."
            try:
                await deliver(row["chat_id"], body)
            except Exception:
                failed += 1
                continue
        with db.lock, db.conn:
            # Compare-and-set on due_ms: a concurrent edit or run is not clobbered.
            db.conn.execute(
                """UPDATE important_dates SET due_ms = ?
                   WHERE chat_id = ? AND name_key = ? AND kind = ? AND due_ms = ?
                     AND day = ? AND lead = ? AND tz = ?""",
                (_due_ms(next_event, row["lead"], tz), row["chat_id"], row["name_key"],
                 row["kind"], row["due_ms"], row["day"], row["lead"], row["tz"]),
            )
    if failed:
        raise RuntimeError("Important date reminder delivery failed")
