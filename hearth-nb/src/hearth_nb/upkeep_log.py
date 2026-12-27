"""A private log of home, car and personal upkeep: what was done, when, and when it is due again (HEA-546).

Code reads every request, so due dates are exact and nothing depends on the model. Each entry waits for a yes, and
the same question covers the reminder when the person asked for one.
"""

from __future__ import annotations

import asyncio
import calendar
import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from hearth_nb.approvals import ImpactTag
from hearth_nb.approvals_store import UPKEEP_LOG_ACTION
from hearth_nb.bills_ledger import _END, _MONTH, _NUMBERS, _PLEASE, _WINDOW, _date, _refuse_secrets, _Say, _window
from hearth_nb.everyday import _MONTHS, _WEEKDAYS
from hearth_nb.flags import flag_env_value
from hearth_nb.reminders.runtime import ParsedDue, default_user_timezone, get_reminder_service, nb_reminders_enabled
from hearth_nb.scheduled_tasks.guard import scheduled_run_active
from hearth_nb.store.db import get_hearth_db

if TYPE_CHECKING:
    from hearth_nb.approvals import ApprovalGate
    from hearth_nb.turn.context import TurnContext

FLAG = "HEARTH_NB_UPKEEP_LOG_ENABLED"
TOOL_NAME = "upkeep_log"
_REMIND_HOUR = 9
_SCHEMA = """CREATE TABLE IF NOT EXISTS upkeep_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, item TEXT NOT NULL, item_key TEXT NOT NULL, action TEXT NOT NULL, category TEXT NOT NULL,
    said TEXT NOT NULL, done_on TEXT NOT NULL, odometer INTEGER NOT NULL DEFAULT 0, distance_unit TEXT NOT NULL DEFAULT '',
    every INTEGER NOT NULL DEFAULT 0, unit TEXT NOT NULL DEFAULT '', every_distance INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)"""

# ---------------------------------------------------------------- words

# What was done, as one of a few kinds, so "changed the oil" and "oil change" are the same job but tire rotation and new tires aren't.
_KINDS = {
    "replace": "change changed changing replace replaced replacing replacement swap swapped swapping",
    "clean": "clean cleaned cleaning flush flushed flushing descale descaled descaling drain drained draining",
    "rotate": "rotate rotated rotating rotation", "align": "align aligned alignment", "sharpen": "sharpen sharpened sharpening",
    "service": "service serviced servicing tune tuned tune-up tuneup", "inspect": "inspect inspected inspection test tested testing",
    "refill": "refill refilled refilling", "seal": "seal sealed sealing reseal resealed", "treat": "treat treated treating",
}
_KIND_OF = {word: kind for kind, words in _KINDS.items() for word in words.split()}
_PAST = r"(?:changed|replaced|swapped(?:\s+out)?|cleaned(?:\s+out)?|flushed|descaled|drained|rotated|aligned|sharpened|serviced|tuned(?:\s+up)?|inspected|tested|refilled|resealed|sealed|treated|did)"
_NOW = r"(?:change|replace|swap|clean|flush|descale|drain|rotate|align|sharpen|service|tune|inspect|test|refill|reseal|seal|treat|do|get|have)"
_HOME = "hvac furnace gutter smoke detector chimney dryer vent water heater softener septic sump fridge refrigerator coil dishwasher boiler radiator humidifier purifier deck lawn mower roof pool filter grout mattress".split()
_CAR = "car truck van motorcycle bike oil tire tyre brake pad rotor transmission coolant wiper spark plug engine cabin timing belt alternator antifreeze".split()
_SELF = "haircut dental dentist teeth toothbrush retainer contact lens eye physical checkup shot vaccine tetanus razor".split()
_KNOWN = {**dict.fromkeys(_CAR, "Car"), **dict.fromkeys(_HOME, "Home"), **dict.fromkeys(_SELF, "Personal")}
_DROP = frozenset("the my our a an and of in on for to at with new out up last next done entry reminder maintenance".split())
_NOT_UPKEEP = re.compile(r"\b(?:meeting|calendar|appointment|e-?mail|message|subscription|reminder|alarm\s+(?:clock|to)|schedule|mind|name|address|number|settings?|language|topic|subject|title|file|document|list|plans?|flight|channel|font)\b", re.I)

_NOT_A_NAME = re.compile(r"\b(?:to|from|into|with|because|that|if|is|are|was|were|has|on|of|and|but|now|it|by|about)\b", re.I)

_LOG = r"(?:the\s+|my\s+|our\s+)?(?:(?:home|house|car|vehicle|personal|household)\s+)?(?:maintenance|upkeep|service)\s+(?:log|history|record|records|list)"
_NAME = r"(?P<name>\S.{0,60}?)"
_COUNT = r"(?:\d{1,3}|two|three|four|five|six|seven|eight|nine|ten|twelve|other)"
_DISTANCE = r"\d{1,3}(?:,\d{3})+|\d{1,7}"
_EVERY = re.compile(
    rf"(?:\b(?:about|roughly|again)\s+)?\b(?:every|each)\s+(?:(?P<distance>{_DISTANCE})\s*(?P<of>miles|mi|km|kilomet(?:er|re)s)\b|(?:(?P<count>{_COUNT})\s+)?(?P<unit>day|week|month|quarter|year)s?\b)"
    r"|\b(?P<word>weekly|monthly|quarterly|yearly|annually|twice\s+a\s+year|once\s+a\s+(?:month|year))\b", re.I)
_OR_EVERY = re.compile(rf"^\s*(?:,\s*)?or\s+(?=(?:every\s+)?(?:{_DISTANCE}|{_COUNT})\s*(?:miles|mi|km|kilomet|days?|weeks?|months?|years?)\b)(?:every\s+)?", re.I)
_WORDS = {"weekly": (1, "week"), "monthly": (1, "month"), "once a month": (1, "month"), "quarterly": (3, "month"), "twice a year": (6, "month")}
_ODOMETER = re.compile(rf"[\s,;(]*(?:\b(?:at|with|around)\s+)?(?<![\w.,])(?P<reading>{_DISTANCE})\s*(?P<of>miles|mi|km|kilomet(?:er|re)s)\b(?:\s+on\s+(?:it|the\s+(?:car|odometer|clock)))?\)?", re.I)
_WHEN = (
    rf"(?P<date>\d{{4}}-\d{{2}}-\d{{2}}|{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?\b(?:,?\s+\d{{4}}\b)?|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}(?:,?\s+\d{{4}}\b)?|\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?"
    rf"|today|tonight|this\s+(?:morning|afternoon|evening)|yesterday|last\s+night|(?:{_COUNT}|an?)\s+(?:days?|weeks?|months?|years?)\s+ago|(?:last\s+)?(?:{'|'.join(_WEEKDAYS)})|last\s+(?:week|month|year|weekend|spring|summer|fall|winter))"
)
_DATE_RE = re.compile(rf"[\s,;(]*(?:\bon\s+|\bback\s+in\s+)?\b{_WHEN}\)?", re.I)
_NOTE = re.compile(r"[\s,;.]*\bnotes?\s*:\s*(?P<note>.+)$", re.I)
_REMIND_TOO = re.compile(r"[\s,;.]*(?:\band\s+)?(?:please\s+)?(?:can\s+you\s+|could\s+you\s+)?\b(?:remind\s+me|set\s+a\s+reminder|add\s+a\s+reminder)(?:\s+(?:again|about\s+(?:it|this)|to\s+(?:do|change|replace|clean|redo)\s+(?:it|this|that|them)(?:\s+again)?|for\s+(?:it|this|the\s+next\s+(?:one|time))|when\s+(?:it['’]?s|it\s+is)\s+due(?:\s+again)?))*", re.I)

_REMIND_IN = re.compile(r"\bremind\s+me(?:\s+again)?\s+in\s+(?P<time>(?:\d{1,3}|two|three|four|five|six|seven|eight|nine|ten|twelve)\s+(?:days|weeks|months|years))\b", re.I)

_TO_LOG = re.compile(_PLEASE + r"(?:log|record|track|add|note|save|put)\b(?:\s+(?:down|that|this|in))*[\s:,]*", re.I)
_IN_LOG = re.compile(rf"\s+(?:to|in|into|on)\s+{_LOG}\b", re.I)
_DID = re.compile(rf"^(?:(?:i|we)(?:['’]ve|\s+have)?\s+)?(?:(?:just|finally|also|already)\s+)*(?P<verb>{_PAST})\s+{_NAME}$", re.I)
_HAD = re.compile(rf"^(?:(?:i|we)(?:['’]ve|\s+have)?\s+)?(?:(?:just|finally|also)\s+)*(?:had|got|gotten)\s+{_NAME}(?:\s+(?P<verb>{_PAST}|done))?$", re.I)
_PASSIVE = re.compile(rf"^{_NAME}\s+(?:(?:was|were|got|have\s+been|has\s+been)\s+)?(?P<verb>{_PAST})$", re.I)
_BARE = re.compile(rf"^(?:(?:an?|my|the|our)\s+)?{_NAME}$", re.I)

_LAST = (
    re.compile(_PLEASE + rf"when\s+was\s+the\s+last\s+time\s+(?:i|we)\s+(?:had\s+)?(?P<verb>{_PAST}|had|got)\s+{_NAME}(?:\s+(?P<verb2>{_PAST}|done))?" + _END, re.I),
    re.compile(_PLEASE + rf"when\s+was\s+the\s+last\s+time\s+{_NAME}\s+(?:was|were|got)\s+(?P<verb>{_PAST})" + _END, re.I),
    re.compile(_PLEASE + rf"(?:my\s+)?last\s+{_NAME}" + _END, re.I),
    re.compile(_PLEASE + rf"when\s+did\s+(?:i|we)\s+last\s+(?P<verb>{_NOW})\s+{_NAME}(?:\s+(?P<verb2>{_PAST}|done))?" + _END, re.I),
    re.compile(_PLEASE + rf"when\s+did\s+(?:i|we)\s+(?P<verb>{_NOW})\s+{_NAME}(?:\s+last)?" + _END, re.I),
    re.compile(_PLEASE + rf"when\s+was\s+(?:the|my|our)\s+last\s+{_NAME}" + _END, re.I),
    re.compile(_PLEASE + rf"when\s+(?:was|were)\s+{_NAME}\s+last\s+(?P<verb>{_PAST})" + _END, re.I),
    re.compile(_PLEASE + rf"how\s+long\s+(?:ago\s+did\s+(?:i|we)|(?:has\s+it\s+been|is\s+it|['’]s\s+it\s+been)?\s*since\s+(?:i|we)(?:\s+last)?)\s+(?P<verb>{_NOW}|{_PAST})\s+{_NAME}" + _END, re.I),
    re.compile(_PLEASE + rf"how\s+long\s+(?:has\s+it\s+been\s+|is\s+it\s+)?since\s+(?:the|my|our)\s+last\s+{_NAME}" + _END, re.I),
    re.compile(_PLEASE + rf"what\s+(?:was\s+(?:the|my)\s+(?:mileage|odometer)(?:\s+reading)?|mileage\s+was\s+it)\s+(?:at|for|when\s+i\s+did)\s+(?:the|my|our)\s+last\s+{_NAME}" + _END, re.I),
)
_NEXT = (
    re.compile(_PLEASE + rf"when(?:['’]s|\s+is|\s+are)\s+(?:(?:the|my|our)\s+)?(?:next\s+)?{_NAME}\s+(?:next\s+)?due(?:\s+(?:again|next|for\s+(?:a\s+)?(?:change|replacement|cleaning|service)))?" + _END, re.I),
    re.compile(_PLEASE + rf"do\s+(?:i|we)\s+(?:need|have)\s+to\s+(?P<verb>{_NOW})\s+{_NAME}(?:\s+(?:yet|soon|again|now))?" + _END, re.I),
    re.compile(_PLEASE + rf"when(?:['’]s|\s+is)\s+(?:the|my|our)\s+next\s+{_NAME}" + _END, re.I),
    re.compile(_PLEASE + rf"when\s+(?:should\s+(?:i|we)|do\s+(?:i|we)\s+(?:need|have)\s+to)\s+(?:next\s+)?(?P<verb>{_NOW})\s+{_NAME}(?:\s+(?:again|next))?" + _END, re.I),
    re.compile(_PLEASE + rf"(?:is|are)\s+(?:the|my|our)\s+{_NAME}\s+(?:due|overdue)(?:\s+(?:yet|soon|again|for\s+(?:a\s+)?(?:change|replacement|cleaning|service)))?" + _END, re.I),
)
_JOBS = r"(?:(?:home|house|car|vehicle|personal|household)\s+)?(?:maintenance|upkeep)(?:\s+(?:tasks?|jobs?|items?|work))?"
_DUE = (
    re.compile(_PLEASE + rf"(?:what|which|what(?:['’]s|\s+is)\s+the)\s+{_JOBS}\s+(?:is\s+|are\s+|do\s+i\s+have\s+)?(?:(?:due|overdue|coming\s+up|coming\s+due|needed|left)(?:\s+(?:or|and)\s+(?:due|overdue))?)(?:\s+{_WINDOW})?" + _END, re.I),
    re.compile(_PLEASE + rf"what(?:['’]s|\s+is)\s+(?:due|overdue|coming\s+up)(?:\s+{_WINDOW})?\s+(?:in|on)\s+{_LOG}" + _END, re.I),
    re.compile(_PLEASE + rf"(?:is\s+(?:there\s+)?|do\s+i\s+have\s+)?any\s+{_JOBS}\s+(?:that(?:['’]s|\s+is)\s+)?(?:due|overdue|coming\s+up)(?:\s+{_WINDOW})?" + _END, re.I),
    re.compile(_PLEASE + rf"(?:show(?:\s+me)?|list|what(?:['’]s|\s+is|\s+are))\s+(?:my\s+|the\s+|all\s+)?(?:upcoming|overdue|due|next)\s+{_JOBS}(?:\s+{_WINDOW})?" + _END, re.I),
)
_SHOW = re.compile(_PLEASE + rf"(?:(?:show(?:\s+me)?|see|view|open|read|list|what(?:['’]s|\s+is)\s+(?:in|on))\s+)(?:all\s+)?(?:of\s+)?{_LOG}" + _END, re.I)
_DONE_SO_FAR = re.compile(_PLEASE + rf"what\s+{_JOBS}\s+(?:have\s+(?:i|we)\s+done|did\s+(?:i|we)\s+do)(?:\s+so\s+far)?" + _END, re.I)
_HISTORY = re.compile(_PLEASE + rf"(?:show(?:\s+me)?|see|list|what(?:['’]s|\s+is))\s+(?:(?:the|my|our|all)\s+)*(?:(?:history|log|record)s?\s+(?:of|for)\s+(?:(?:the|my|our|all)\s+)*{_NAME}|(?P<name2>\S.{{0,60}}?)\s+history)" + _END, re.I)
_DELETE_LAST = re.compile(_PLEASE + rf"(?:delete|remove|undo)\s+(?:the|my|our)\s+(?:last|latest|most\s+recent)\s+{_NAME}\s+(?:entry|log|record)" + _END, re.I)
_DELETE_ALL = re.compile(_PLEASE + rf"(?:delete|remove|take)\s+{_NAME}\s+(?:from|off|out\s+of)\s+{_LOG}" + _END, re.I)
_INTERVAL = re.compile(_PLEASE + rf"(?:change|set|update|make)\s+{_NAME}(?:['’]s)?(?:\s+(?:interval|schedule|cycle|due))?(?:\s+(?:to|for|at))?\W*$", re.I)
_REMIND = re.compile(
    _PLEASE + rf"(?:remind\s+me|(?:add|set|create|make)\s+(?:me\s+)?(?:a|an|the)\s+(?:apple\s+)?reminder)\s+(?:(?:when|for\s+when)\s+{_NAME}\s+(?:is|are|comes?)\s+due(?:\s+again)?|(?:about|for)\s+(?:the|my|our)\s+next\s+(?P<name2>\S.{{0,60}}?))" + _END, re.I)
_MIGHT = re.compile(rf"\b(?:{_PAST}|had|got|gotten|log|record|track|every|last|due|overdue|maintenance|upkeep|history|next|since|{'|'.join(_KNOWN)})\w*", re.I)

EXAMPLE = '"I changed the HVAC filter today, remind me every 3 months"'
EMPTY = f"Your maintenance log is empty. To add something, say {EXAMPLE}."


@dataclass(frozen=True)
class Entry:
    item: str
    action: str
    said: str  # the person's own word for it, such as "changed"
    done_on: date
    odometer: int = 0
    distance_unit: str = ""
    every: int = 0
    unit: str = ""
    every_distance: int = 0
    note: str = ""
    id: int = 0

    @property
    def key(self) -> str:
        return " ".join(sorted(_split(self.item)[0]))

    @property
    def category(self) -> str:
        return next((_KNOWN[word] for word in (*_CAR, *_SELF, *_HOME) if word in _split(self.item)[0]), "Other")

    def due(self) -> date | None:
        if not self.every:
            return None
        if self.unit in {"day", "week"}:
            return self.done_on + timedelta(days=self.every * (7 if self.unit == "week" else 1))
        months = self.done_on.month - 1 + self.every * (12 if self.unit == "year" else 1)
        year, month = self.done_on.year + months // 12, months % 12 + 1
        return date(year, month, min(self.done_on.day, calendar.monthrange(year, month)[1]))


def enabled() -> bool:
    return flag_env_value(FLAG)


def _today() -> date:
    return datetime.now(ZoneInfo(default_user_timezone())).date()


# ---------------------------------------------------------------- names


def _split(name: str) -> tuple[frozenset[str], str]:
    """The words that name the thing, and the kind of job if the name says it ("oil change")."""
    words = [word for word in re.findall(r"[^\W_]+(?:-up)?", re.sub(r"['’]s\b", "", name).casefold()) if word not in _DROP]
    kinds = [_KIND_OF[word] for word in words if word in _KIND_OF]
    things = [word for word in words if word not in _KIND_OF]
    things = [word[:-3] + "y" if word.endswith("ies") and len(word) > 4 else word[:-1] if word.endswith("s") and not word.endswith("ss") and len(word) > 3 else word for word in things]
    if "filter" in things:  # one filter, two names
        things = ["hvac" if word in {"furnace", "ac"} else word for word in things]
    return frozenset(things), kinds[-1] if kinds else ""


def _kind(verb: str | None) -> str:
    return next((_KIND_OF[word] for word in re.findall(r"[a-z]+", (verb or "").casefold()) if word in _KIND_OF), "")


def _known(name: str) -> bool:
    return any(word in _KNOWN for word in _split(name)[0])


class Log:
    """One log for each chat. The table is made on first use, so hearth.db is untouched while the flag is off."""

    def __init__(self, data_dir: Path, chat_id: str) -> None:
        self._db, self.chat_id = get_hearth_db(data_dir), str(chat_id)
        with self._db.lock, self._db.conn as conn:
            conn.execute(_SCHEMA)

    def all(self) -> list[Entry]:
        """Newest first."""
        with self._db.lock:
            rows = self._db.conn.execute("SELECT * FROM upkeep_log WHERE chat_id=? ORDER BY done_on DESC, id DESC", (self.chat_id,)).fetchall()
        return [Entry(row["item"], row["action"], row["said"], date.fromisoformat(row["done_on"]), row["odometer"], row["distance_unit"], row["every"], row["unit"], row["every_distance"],
                      row["note"], row["id"]) for row in rows]

    def latest(self) -> list[Entry]:
        """The newest entry of each job."""
        found: dict[tuple[str, str], Entry] = {}
        for entry in self.all():
            found.setdefault((entry.key, entry.action), entry)
        return list(found.values())

    def find(self, name: str, verb: str | None = None) -> list[Entry]:
        """Every entry of the job meant by these words, newest first. Raises when two jobs fit."""
        things, kind = _split(name)
        kind = _kind(verb) or kind
        jobs = [entry for entry in self.latest() if things and things <= _split(entry.item)[0] and (not kind or not entry.action or entry.action == kind)]
        jobs = [entry for entry in jobs if entry.key == " ".join(sorted(things))] or jobs
        if len(jobs) > 1:
            raise _Say(f"Which one do you mean: {' or '.join(_job(entry) for entry in jobs)}?")
        return [entry for entry in self.all() if jobs and (entry.key, entry.action) == (jobs[0].key, jobs[0].action)]

    def add(self, entry: Entry) -> None:
        with self._db.lock, self._db.conn as conn:
            conn.execute(
                "INSERT INTO upkeep_log (chat_id, item, item_key, action, category, said, done_on, odometer, distance_unit, every, unit, every_distance, note, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.chat_id, entry.item, entry.key, entry.action, entry.category, entry.said, entry.done_on.isoformat(), entry.odometer, entry.distance_unit, entry.every, entry.unit,
                 entry.every_distance, entry.note, datetime.now(timezone.utc).isoformat()))

    def set_interval(self, entry: Entry) -> int:
        with self._db.lock, self._db.conn as conn:
            return conn.execute("UPDATE upkeep_log SET every=?, unit=?, every_distance=?, distance_unit=? WHERE id=? AND chat_id=?",
                                (entry.every, entry.unit, entry.every_distance, entry.distance_unit, entry.id, self.chat_id)).rowcount

    def delete(self, ids: list[int]) -> int:
        with self._db.lock, self._db.conn as conn:
            return sum(conn.execute("DELETE FROM upkeep_log WHERE id=? AND chat_id=?", (number, self.chat_id)).rowcount for number in ids)


# ---------------------------------------------------------------- showing


def _job(entry: Entry) -> str:
    """ "HVAC filter (changed)", or just "Oil change" when the name already says it."""
    return entry.item if not entry.said or _split(entry.item)[1] else f"{entry.item} ({entry.said})"


def _distance(value: int, unit: str) -> str:
    return f"{value:,} {unit or 'miles'}"


def _interval(entry: Entry) -> str:
    parts = [f"{entry.every} {entry.unit}s" if entry.every > 1 else entry.unit] if entry.every else []
    if entry.every_distance:
        parts.append(_distance(entry.every_distance, entry.distance_unit))
    return f"every {' or '.join(parts)}" if parts else ""


def _next(entry: Entry, today: date) -> str:
    due, parts = entry.due(), []
    if due:
        parts.append(f"was due on {_date(due)}" if due < today else "is due today" if due == today else f"is due on {_date(due)}")
    if entry.every_distance and entry.odometer:
        parts.append(f"{'or' if due else 'is due'} at {_distance(entry.odometer + entry.every_distance, entry.distance_unit)}")
    return " ".join(parts)


def _done(entry: Entry) -> str:
    return _date(entry.done_on) + (f", at {_distance(entry.odometer, entry.distance_unit)}" if entry.odometer else "") + (f" ({entry.note})" if entry.note else "")


def _ago(day: date, today: date) -> str:
    days = (today - day).days
    return "today" if days == 0 else "yesterday" if days == 1 else f"{days} days ago"


# ---------------------------------------------------------------- reading a request


def read_past(words: str, today: date) -> date:
    """The latest day, up to today, that these words mean."""
    said = re.sub(r"\s+", " ", words.strip().casefold())
    try:
        if said in {"today", "tonight", "this morning", "this afternoon", "this evening"}:
            return today
        if said in {"yesterday", "last night"}:
            return today - timedelta(days=1)
        if match := re.fullmatch(r"(\w+) (day|week|month|year)s? ago", said):
            count = 1 if match[1] in {"a", "an"} else _NUMBERS.get(match[1]) or int(match[1])
            if match[2] in {"day", "week"}:
                return today - timedelta(days=count * (7 if match[2] == "week" else 1))
            months = today.year * 12 + today.month - 1 - count * (12 if match[2] == "year" else 1)
            return date(months // 12, months % 12 + 1, min(today.day, calendar.monthrange(months // 12, months % 12 + 1)[1]))
        if (weekday := _WEEKDAYS.get(said.removeprefix("last "))) is not None:
            return today - timedelta(days=(today.weekday() - weekday) % 7 or 7)
        if said.startswith("last "):
            raise _Say(f"Which day was that? Please write it like June 5 instead of “{words.strip()}”.")
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", said):
            day = date.fromisoformat(said)
        else:
            if match := re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?", said):
                month, number = int(match[1]), int(match[2])
                if month != number and month <= 12 and number <= 12:
                    raise _Say(f"Is {words.strip()} {calendar.month_name[month]} {number} or {calendar.month_name[number]} {month}? Please write the month's name.")
                month, number = (number, month) if month > 12 else (month, number)
                year = int(match[3]) + (2000 if len(match[3]) == 2 else 0) if match[3] else 0
            else:
                month = next(_MONTHS[word] for word in re.findall(r"[a-z]+", said) if word in _MONTHS)
                numbers = [int(number) for number in re.findall(r"\d+", said)]
                number, year = numbers[0], numbers[1] if len(numbers) > 1 else 0
            years = [year] if year else [one for one in range(today.year, today.year - 9, -1) if number <= calendar.monthrange(one, month)[1] and date(one, month, number) <= today]
            day = date(years[0], month, number)
    except (ValueError, IndexError, OverflowError):
        raise _Say(f"“{words.strip()}” isn't a date I can use. Please write it like June 5.") from None
    if day > today:
        raise _Say(f"{_date(day)} hasn't happened yet. I only log things that are done.")
    return day


def _unit(words: str) -> str:
    return "km" if words.casefold().startswith("k") else "miles"


def read_interval(text: str) -> tuple[dict[str, Any], str]:
    """How often, in time, distance or both, and the text without it."""
    found: dict[str, Any] = {}
    match = _EVERY.search(text)
    while match:
        if match["distance"]:
            found["every_distance"], found["distance_unit"] = int(match["distance"].replace(",", "")), _unit(match["of"])
        elif word := match["word"]:
            found["every"], found["unit"] = _WORDS.get(" ".join(word.casefold().split()), (1, "year"))
        else:
            unit, count = match["unit"].casefold(), (match["count"] or "1").casefold()
            every = _NUMBERS.get(count) or int(count)
            found["every"], found["unit"] = (every * 3, "month") if unit == "quarter" else (every, unit)
        rest = text[match.end():]
        text = f"{text[: match.start()]} {rest}"
        if more := _OR_EVERY.match(rest):
            text = f"{text[: match.start()]} every {rest[more.end():]}"
            match = _EVERY.search(text)
        else:
            break
    if found.get("every", 1) < 1 or found.get("every_distance", 1) < 1:
        raise _Say("How often should it be? For example: every 3 months.")
    return found, text


def _log(log: Log, text: str, today: date) -> tuple[Entry, bool] | None:
    """The entry a message asks for, and whether a reminder was asked for too."""
    if "?" in text or re.search(r"\b(?:didn['’]?t|haven['’]?t|not|never|should|will|going\s+to|need\s+to|want\s+to)\b", _NOTE.split(text)[0], re.I):
        return None
    note = _NOTE.search(text)
    body = text[: note.start()] if note else text
    asked, in_log = bool(_TO_LOG.match(body)), bool(_IN_LOG.search(body))
    body = _IN_LOG.sub(" ", body)
    body = re.sub(_PLEASE, "", _TO_LOG.sub("", body, count=1) if asked else body, flags=re.I)
    body = _REMIND_IN.sub(r" remind me every \g<time>", body)
    remind = bool(_REMIND_TOO.search(body))
    interval, body = read_interval(_REMIND_TOO.sub(" ", body, count=1))
    odometer = _ODOMETER.search(body)
    if odometer:
        body = f"{body[: odometer.start()]} {body[odometer.end():]}"
    when = _DATE_RE.search(body)
    if when:
        body = f"{body[: when.start()]} {body[when.end():]}"
    body = re.sub(r"(?:[\s,;.]+(?:and|at|on|again|please|thanks))*[\s,;.!]*$", "", " ".join(body.split()))
    match = _DID.match(body) or _HAD.match(body) or _PASSIVE.match(body)
    named = match or _BARE.match(body)
    if named is None:
        return None
    name = re.sub(r"^(?:(?:the|my|our|a|an|new)\s+)+", "", named["name"].strip(" ,;.:\"“”'"), flags=re.I)
    said = (match["verb"] or "").casefold() if match else ""
    if match and not said and re.match(r"new\s", named["name"], re.I):
        said = "replaced"  # "got new tires"
    if not _split(name)[0] or len(name.split()) > 6 or _NOT_UPKEEP.search(name) or _NOT_A_NAME.search(name):
        return None
    # A remark nobody asked to log must be a job, such as "changed" or "oil change", on something that is clearly upkeep,
    # or a job with both a day and how often. "I had water today" is neither.
    job = bool(_kind(said) or _split(name)[1])
    familiar = _known(name) or bool(log.find(name, said))
    dated = bool(when or remind or odometer)
    if not (in_log or (asked and familiar) or (asked and match and job) or (familiar and (match or dated) and (job or odometer) and (dated or not interval))
            or (match and job and interval and (when or remind)) or (match and when and not said and _split(name)[0] <= set(_SELF))):
        return None
    done_on = read_past(when["date"], today) if when else today
    note_text = " ".join(note["note"].split()).strip(" .")[:200] if note else ""
    _refuse_secrets(name, note_text)
    said = "" if said in {"did", "done"} else said
    kind = _kind(said) or _split(name)[1]
    entry = Entry(name[0].upper() + name[1:], kind, said, done_on, int(odometer["reading"].replace(",", "")) if odometer else 0, _unit(odometer["of"]) if odometer else "", note=note_text, **{
        key: value for key, value in interval.items() if key != "distance_unit"})
    if interval.get("distance_unit"):
        if entry.distance_unit and entry.distance_unit != interval["distance_unit"]:
            raise _Say("Please use miles or kilometers for both, not one of each.")
        entry = replace(entry, distance_unit=interval["distance_unit"])
    if before := log.find(name, said or kind):
        # The same job keeps its first name, and its interval unless a new one was given.
        entry = replace(entry, item=before[0].item)
        if not interval:
            entry = replace(entry, every=before[0].every, unit=before[0].unit, every_distance=before[0].every_distance, distance_unit=entry.distance_unit or before[0].distance_unit)
    if remind and not entry.every:
        raise _Say(f"How often should I remind you? Please say it in one message, such as {EXAMPLE}.")
    return entry, remind


# ---------------------------------------------------------------- reminders


async def _reminder(ctx: TurnContext, entry: Entry) -> dict[str, Any]:
    """Where and when a reminder would go. Apple Reminders first, as the person sees it on every device."""
    from hearth_nb import apple_reminders as apple

    due = entry.due()
    if due is None:
        why = "it depends on the distance driven" if entry.every_distance else "you haven't told me how often it's due"
        raise _Say(f"I can't pick a day for {entry.item}, because {why}. You can say “set {entry.item} to every 6 months”.")
    when = datetime.combine(due, datetime.min.time().replace(hour=_REMIND_HOUR), ZoneInfo(default_user_timezone()))
    if due < _today() or when <= datetime.now(timezone.utc):
        raise _Say(f"{entry.item} {_next(entry, _today())}, so there is no later day to remind you on. Log it once it's done, and I can remind you about the next one.")
    title = f"{entry.item} is due (last done {_date(entry.done_on)})"
    if apple.nb_apple_reminders_enabled():
        target = await asyncio.to_thread(apple._backend().resolve_list, None)  # macOS may be asking for access
        if isinstance(target, str):
            raise _Say(target)
        try:
            apple.enforce_list_write_guard(target.title)
        except apple.AppleReminderClarify as exc:
            raise _Say(exc.question) from None
        shown = apple._format_due_display(when)
        return {"where": f"your {target.title} list in Apple Reminders", "at": when.isoformat(), "title": title,
                "apple": apple.build_tool_payload(apple.ResolvedAppleReminder(title, when, shown, target.title, target.calendar_id))}
    if nb_reminders_enabled() and get_reminder_service(ctx.settings) is not None:
        return {"where": "this chat", "at": when.isoformat(), "title": title}
    raise _Say("Reminders are turned off, so I can't add one.")


def _at(reminder: dict[str, Any]) -> str:
    when = datetime.fromisoformat(reminder["at"])
    return f"{_date(when.date())} at {when.hour % 12 or 12}:{when:%M %p}"


# ---------------------------------------------------------------- answers


def _due_list(log: Log, words: str | None, today: date) -> str:
    start, end, said = _window(words or "", today)
    jobs = [(due, entry) for entry in log.latest() if (due := entry.due())]
    late = sorted((due, entry.item, entry) for due, entry in jobs if due < today)
    soon = sorted((due, entry.item, entry) for due, entry in jobs if start <= due <= end and due >= today)
    lines = [*(["Overdue:"] if late else []), *(f"- {entry.item}: was due on {_date(due)}, last done {_date(entry.done_on)}" for due, _item, entry in late),
             *([f"Due {said}:"] if soon else []), *(f"- {entry.item}: {_date(due)}, last done {_date(entry.done_on)}" for due, _item, entry in soon)]
    by_distance = [f"- {entry.item}: at {_distance(entry.odometer + entry.every_distance, entry.distance_unit)}" for entry in log.latest() if entry.every_distance and entry.odometer]
    if not lines:
        lines = [f"Nothing in your maintenance log is due {said}."]
    return "\n".join([*lines, *(["By distance:", *by_distance] if by_distance else [])])


def _whole(log: Log, today: date) -> str:
    groups: dict[str, list[Entry]] = {}
    for entry in log.latest():
        groups.setdefault(entry.category, []).append(entry)
    lines = ["Your maintenance log:"]
    for category in sorted(groups, key=lambda name: (name == "Other", name)):
        lines.append(f"{category}:")
        lines += [f"- {_job(entry)}: last done {_done(entry)}" + (f"; {_next(entry, today)}" if _next(entry, today) else "") for entry in sorted(groups[category], key=lambda one: one.item)]
    return "\n".join(lines)


def _answer(log: Log, text: str, today: date) -> str | None:
    due = next(filter(None, (pattern.match(text) for pattern in _DUE)), None)
    if due or _SHOW.match(text) or _DONE_SO_FAR.match(text):
        if not log.all():
            return EMPTY
        return _due_list(log, due["window"], today) if due else _whole(log, today)
    if (match := _HISTORY.match(text)) and (entries := log.find(match["name"] or match["name2"])):
        return "\n".join([f"{_job(entries[0])}, {len(entries)} {'entry' if len(entries) == 1 else 'entries'}:", *(f"- {_done(entry)}" for entry in entries[:30])])
    if match := next(filter(None, (pattern.match(text) for pattern in _LAST)), None):
        verb = match.groupdict().get("verb2") or match.groupdict().get("verb")
        if entries := log.find(match["name"], verb):
            entry = entries[0]
            coming = _next(entry, today)
            return f"{_job(entry)}: last done {_ago(entry.done_on, today)}, on {_done(entry)}." + (f" It {coming}." if coming else "")
        if _known(match["name"]) and (_kind(verb) or _split(match["name"])[1]):
            return f"I don't have that in your maintenance log. To add it, say {EXAMPLE}."
        return None
    if match := next(filter(None, (pattern.match(text) for pattern in _NEXT)), None):
        if not (entries := log.find(match["name"], match.groupdict().get("verb"))):
            return None
        coming = _next(entries[0], today)
        return f"{_job(entries[0])} {coming}. You last did it on {_done(entries[0])}." if coming else (
            f"You last did {_job(entries[0])} on {_done(entries[0])}. I don't know how often it's due. You can say “set {entries[0].item} to every 6 months”.")
    return None


# ---------------------------------------------------------------- the turn and the yes


def should_run(ctx: TurnContext) -> bool:
    text = ctx.user_text.strip()
    return bool(enabled() and ctx.user_id and not scheduled_run_active() and ctx.model_user_text is None and ctx.doc_view is None and not ctx.file_context
                and len(text) <= 300 and "\n" not in text and _MIGHT.search(text))


async def _proposal(ctx: TurnContext, log: Log, text: str, today: date) -> dict[str, Any] | None:
    if (match := _REMIND.match(text)) and (entries := log.find(match["name"] or match["name2"])):
        return {"kind": "remind", "item": entries[0].item, "reminder": await _reminder(ctx, entries[0])}
    if match := _DELETE_LAST.match(text) or _DELETE_ALL.match(text):
        if not (entries := log.find(match["name"])):
            if match.re is _DELETE_LAST and not _known(match["name"]):
                return None
            raise _Say(f"I don't have {match['name']} in your maintenance log. Nothing was changed.")
        chosen = entries[:1] if match.re is _DELETE_LAST else entries
        return {"kind": "delete", "item": _job(entries[0]), "ids": [entry.id for entry in chosen], "days": [_date(entry.done_on) for entry in chosen[:5]]}
    interval, rest = read_interval(text)
    if interval and (match := _INTERVAL.match(rest)) and (entries := log.find(match["name"])):
        old = entries[0]
        new = replace(old, **{"every": 0, "unit": "", "every_distance": 0, **interval})
        return {"kind": "interval", "entry": _pack(new), "was": _interval(old)}
    if (found := _log(log, text, today)) is None:
        return None
    entry, remind = found
    payload: dict[str, Any] = {"kind": "log", "entry": _pack(entry)}
    if remind:
        payload["reminder"] = await _reminder(ctx, entry)
    return payload


async def handle_turn(ctx: TurnContext) -> str | None:
    """The reply, or None when the message is about something else."""
    text, today = " ".join(ctx.user_text.split()), _today()
    try:
        log = Log(Path(ctx.settings.data_dir), str(ctx.chat_id))
        payload = await _proposal(ctx, log, text, today)
        if payload is None:
            return _answer(log, text, today)
    except _Say as reply:
        return str(reply)
    except sqlite3.Error:
        return "I couldn't open your maintenance log just now. Nothing was changed."
    from hearth_nb.channels.telegram_approvals import approval_gate_for

    ctx.approval_gate = gate = ctx.approval_gate or approval_gate_for(ctx.settings)
    register_upkeep_executor(gate, ctx.settings)
    return gate.request(str(ctx.chat_id), action_type=UPKEEP_LOG_ACTION, impact=ImpactTag.DESTRUCTIVE if payload["kind"] == "delete" else ImpactTag.OUTBOUND, summary="", user_id=ctx.user_id, payload=payload)


def _pack(entry: Entry) -> dict[str, Any]:
    return {**entry.__dict__, "done_on": entry.done_on.isoformat()}


def _unpack(data: dict[str, Any]) -> Entry:
    return Entry(**{**data, "done_on": date.fromisoformat(data["done_on"])})


def approval_summary(payload: dict[str, Any]) -> str:
    kind, reminder = payload["kind"], payload.get("reminder")
    if kind == "remind":
        return f"Add a reminder to {reminder['where']} for {_at(reminder)}: {reminder['title']}"
    if kind == "delete":
        count = len(payload["ids"])
        more = f" and {count - len(payload['days'])} more" if count > len(payload["days"]) else ""
        return f"Delete {'this entry' if count == 1 else f'all {count} entries'} for {payload['item']} from your maintenance log: {'; '.join(payload['days'])}{more}"
    entry = _unpack(payload["entry"])
    coming = _next(entry, _today())
    if kind == "interval":
        return f"Set {entry.item} to {_interval(entry)} in your maintenance log{f' (was {was})' if (was := payload['was']) else ''}." + (f" It {coming}." if coming else "")
    lines = ["Add this to your maintenance log:", f"- {_job(entry)}: {_done(entry)}"]
    if _interval(entry):
        lines.append(f"- Repeats {_interval(entry)}" + (f", so it {coming}" if coming else ""))
    if reminder:
        lines.append(f"And add a reminder to {reminder['where']} for {_at(reminder)}: {reminder['title']}")
    return "\n".join(lines)


def register_upkeep_executor(gate: ApprovalGate, settings: Any) -> None:
    def execute(payload: dict[str, Any]) -> str:
        if not enabled() or scheduled_run_active():
            return "The maintenance log is turned off. I didn't change anything."
        log, kind = Log(Path(settings.data_dir), payload["_hearth_chat_id"]), payload["kind"]
        try:
            if kind == "remind":
                return _add_reminder(payload)
            if kind == "delete":
                count = log.delete(payload["ids"])
                return f"Deleted {count} {'entry' if count == 1 else 'entries'} for {payload['item']}." if count else "That was already gone from your maintenance log."
            entry = _unpack(payload["entry"])
            if kind == "interval":
                return f"{entry.item} now repeats {_interval(entry)}." if log.set_interval(entry) else "That entry is gone from your maintenance log, so I didn't change anything."
            log.add(entry)
        except sqlite3.Error:
            return "I couldn't save that. Nothing was changed."
        said = f"Logged {_job(entry)}: {_done(entry)}." + (f" It {coming}." if (coming := _next(entry, _today())) else "")
        if payload.get("reminder"):
            return f"{said} {_add_reminder(payload)}"
        return said + (f"\nTo be told when it's due, say “remind me when {entry.item} is due”." if (due := entry.due()) and due > _today() else "")

    def _add_reminder(payload: dict[str, Any]) -> str:
        from hearth_nb.apple_reminders import execute_apple_reminders_add, nb_apple_reminders_enabled

        reminder = payload["reminder"]
        if item := reminder.get("apple"):
            return execute_apple_reminders_add(item, approval_id=payload["action_id"]) if nb_apple_reminders_enabled() else "Apple Reminders is turned off, so I didn't add a reminder."
        when, service = datetime.fromisoformat(reminder["at"]), get_reminder_service(settings)
        if service is None or not nb_reminders_enabled():
            return "Reminders are turned off, so I didn't add one."
        if when <= datetime.now(timezone.utc):
            return "The reminder time has already passed, so I didn't add it."
        # Straight from this thread: it is the bot's own loop, which has to hold the timer.
        chat_id = payload["_hearth_chat_id"]
        return service.create_now(chat_id=chat_id, source_message_id=f"upkeep:{chat_id}:{reminder['title']}:{reminder['at']}", text=reminder["title"],
                                  due=ParsedDue(when.astimezone(timezone.utc), _at(reminder)), tz=default_user_timezone())[1]

    gate.register_executor(UPKEEP_LOG_ACTION, execute)
