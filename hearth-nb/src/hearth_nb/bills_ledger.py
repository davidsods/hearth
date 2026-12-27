"""A private list of subscriptions and recurring bills: what they cost, when they renew, how to cancel (HEA-542).

Code reads every request, so the totals are exact and nothing depends on the model. Each change waits for a yes.
Nothing here contacts a company, a bank or a website: cancelling gives a checklist, and the person does it.
"""

from __future__ import annotations

import calendar
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from hearth_nb.approvals import ImpactTag
from hearth_nb.approvals_store import BILLS_LEDGER_ACTION
from hearth_nb.everyday import _MONTHS, _WEEKDAYS
from hearth_nb.flags import flag_env_value
from hearth_nb.notebook.store import REFUSE_SECRET, contains_secret
from hearth_nb.reminders.runtime import ParsedDue, default_user_timezone, get_reminder_service, nb_reminders_enabled
from hearth_nb.scheduled_tasks.guard import scheduled_run_active
from hearth_nb.secret_redaction import redact_credentials
from hearth_nb.store.db import get_hearth_db

if TYPE_CHECKING:
    from hearth_nb.approvals import ApprovalGate
    from hearth_nb.turn.context import TurnContext

FLAG = "HEARTH_NB_BILLS_LEDGER_ENABLED"
TOOL_NAME = "bills_ledger"
_MAX_AMOUNT = Decimal(1_000_000)
_REMIND_HOUR = 9
_SOON_DAYS = 30
_SCHEMA = """CREATE TABLE IF NOT EXISTS recurring_bills (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, name TEXT NOT NULL, name_key TEXT NOT NULL,
    amount TEXT NOT NULL, currency TEXT NOT NULL, every INTEGER NOT NULL, unit TEXT NOT NULL,
    due_on TEXT NOT NULL DEFAULT '', due_day INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'active',
    how_to_cancel TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL, UNIQUE (chat_id, name_key))"""

# ---------------------------------------------------------------- words

_BILLS = r"(?:(?:recurring|regular|monthly|yearly|annual|household)\s+)*(?:subscriptions?|subs|memberships?|bills?|recurring\s+(?:payments?|charges?|costs?|expenses?))(?:\s+(?:and|or|&)\s+(?:subscriptions?|memberships?|bills?))?(?:\s+(?:list|ledger|tracker))?"
_PLEASE = r"^\W*(?:(?:hi|hey|hello|ok|okay|hearth|please|can\s+you|could\s+you|would\s+you)\b[\s,]*)*"
_END = r"(?:[\s,]+(?:please|thanks|thank\s+you|now|right\s+now|currently|total|in\s+total|altogether))*\W*$"
_SYMBOLS = {"$": "USD", "US$": "USD", "€": "EUR", "£": "GBP"}
_CODES = {"dollar": "USD", "dollars": "USD", "bucks": "USD", "usd": "USD", "euro": "EUR", "euros": "EUR", "eur": "EUR", "pounds": "GBP", "gbp": "GBP",
          "cad": "CAD", "aud": "AUD", "mxn": "MXN", "chf": "CHF"}
_NUMBERS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twelve": 12, "other": 2, "a": 1, "one": 1}
_AMOUNT = r"(?P<symbol>US\$|[$€£])?\s?(?P<number>\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)(?![\d,.]*\d|(?:st|nd|rd|th)\b|[/-]\d|\s*%)(?:\s?(?P<code>" + "|".join(sorted(_CODES, key=len, reverse=True)) + r")\b)?"
_CYCLE = (
    r"(?P<cycle>(?:every|each)\s+(?:(?P<count>\d{1,2}|two|three|four|five|six|seven|eight|nine|ten|twelve|other)\s+)?(?P<unit>week|month|quarter|year)s?\b"
    r"|(?:\ba\b|\bper\b|/)\s*(?P<per>week|wk|month|mo|quarter|year|yr)\b"
    r"|\b(?P<word>weekly|fortnightly|monthly|quarterly|semi-?annually|semi-?annual|half-?yearly|twice\s+a\s+year|yearly|annually|annual)\b)"
)
_CYCLE_RE = re.compile(_CYCLE, re.I)
_PRICE_RE = re.compile(r"(?<![\w#/.,-])" + _AMOUNT, re.I)
_UNCLEAR_CYCLE = re.compile(r"\bbi-?(?:weekly|monthly|annual(?:ly)?)\b", re.I)
_WORDS = {"weekly": (1, "week"), "fortnightly": (2, "week"), "monthly": (1, "month"), "quarterly": (3, "month"), "yearly": (1, "year"), "annually": (1, "year"), "annual": (1, "year")}

_MONTH = r"(?:" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\b\.?"
_DAY = r"\d{1,2}(?:st|nd|rd|th)?\b"
_DATE = (
    rf"(?P<date>\d{{4}}-\d{{2}}-\d{{2}}|{_MONTH}\s+{_DAY}(?:,?\s+\d{{4}}\b)?|{_DAY}\s+(?:of\s+)?{_MONTH}(?:,?\s+\d{{4}}\b)?|\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?"
    rf"|(?:the\s+)?\d{{1,2}}(?:st|nd|rd|th)\b(?:\s+(?:day\s+)?of\s+(?:the|each|every)\s+month)?|today|tomorrow|in\s+\d{{1,3}}\s+days?|(?:next\s+)?(?:{'|'.join(_WEEKDAYS)})s?)"
)
_RENEWS = r"(?:(?:and\s+)?(?:(?:it|that|which)\s+)?(?:now\s+)?(?:auto-?\s?)?(?:renews?|renewing|renewal|next\s+(?:payment|charge|bill|renewal|due)|due|bills|billed|charged|charges|paid|starting|starts)(?:\s+(?:date|day|is|it|me|next|to|due))*\s+)"
_DATE_RE = re.compile(rf"[\s,;.]*(?:{_RENEWS}(?:on\s+)?|\bon\s+){_DATE}", re.I)
_BARE_DATE_RE = re.compile(rf"\bto\s+{_DATE}", re.I)
_HOW_TO_CANCEL = re.compile(r"[\s,;.]*(?:\band\s+)?(?:\b(?:how\s+to\s+)?cancel(?:\s+method)?\s*:\s*|\b(?:to\s+)?cancel(?:\s+it)?,?\s+(?=(?:by|at|through|via|with|online|in\s+(?:the|my)|from\s+the|call)\b))(?P<how>.+)$", re.I)
_NOTE = re.compile(r"[\s,;.]*\bnotes?\s*:\s*(?P<note>.+)$", re.I)

_NAME = r"(?P<name>\S.{0,70}?)"
_ADD = (
    re.compile(_PLEASE + rf"(?:add|track|log|record|save|put)\s+{_NAME}\s+(?:to|in|on|into)\s+(?:my|our|the)\s+{_BILLS}" + _END, re.I),
    re.compile(_PLEASE + rf"i\s+pay\s+(?:for\s+)?{_NAME}[\s,]+(?:so\s+)?(?:please\s+)?(?:add|track|log|save|put)\s+(?:it|that|this)\s+(?:to|in|on|into)\s+(?:my|our|the)\s+{_BILLS}" + _END, re.I),
    re.compile(_PLEASE + rf"(?:(?:add|track|log|record|save)\s+)?(?:a\s+|my\s+|the\s+|our\s+)?(?:new\s+)?(?:recurring\s+)?(?:subscription|bill|membership)\s*(?:for|to|called|:)\s*{_NAME}" + _END, re.I),
)
_ADD_PRICED = re.compile(_PLEASE + rf"(?:add|track|log|record|save)\s+(?P<name>\S.{{0,70}}?\s+(?:subscription|membership|bill|insurance|payment))(?:\s+to\s+(?:my|the)\s+list)?" + _END, re.I)
_KIND = re.compile(r"\s+(?:subscription|sub|membership|plan|bill|payment)s?$", re.I)
_CHANGE = re.compile(
    _PLEASE + r"(?:change|update|set|move|correct|fix)\b|\b(?:went\s+(?:up|down)|is\s+now|now\s+(?:costs?|renews?|is)|(?:has\s+)?(?:increased|dropped|gone\s+up|gone\s+down)|raised)\b|\b(?:is|costs?)\s.*\bnow\W*$", re.I)
_OTHER_TOOLS = re.compile(r"\b(?:remind\w*|alarm|timer|calendar|event|appointment|meeting|e-?mail|message|text|draft|note\s+to|website|password|search|look\s+up|find)\b|\?", re.I)
_CHANGE_WORDS = frozenset("""change update set move correct fix my our the a an to for of is are now costs cost price amount rate renewal renews renew date day due billing cycle went up down has increased dropped gone raised
subscription subscriptions membership plan bill bills payment from and it its please hi hey hello ok okay hearth can could would you on in list ledger s just by they""".split())
_STATUS = (
    ("paused", re.compile(_PLEASE + rf"(?:pause|put)\s+{_NAME}(?:\s+on\s+(?:hold|pause))?" + _END, re.I)),
    ("active", re.compile(_PLEASE + rf"(?:resume|unpause|restart|reactivate)\s+{_NAME}" + _END, re.I)),
    ("cancelled", re.compile(_PLEASE + rf"(?:i|we)(?:['’]ve|\s+have)?\s+(?:(?:already|just|now|finally)\s+)*cancell?ed\s+{_NAME}" + _END, re.I)),
)
_MARK = re.compile(_PLEASE + rf"mark\s+{_NAME}\s+(?:as\s+)?(?P<status>paused|active|cancell?ed)" + _END, re.I)
_REMOVE = re.compile(_PLEASE + rf"(?:remove|delete|drop|take)\s+{_NAME}\s+(?:from|off|out\s+of)\s+(?:my|our|the)\s+{_BILLS}" + _END, re.I)
_CANCEL = re.compile(
    _PLEASE + rf"(?:(?:how\s+(?:do|can|would)\s+i|help\s+me|i\s+(?:want|need|have\s+decided|decided)\s+to|i['’]d\s+like\s+to|let['’]s)\s+)?(?:cancel|unsubscribe\s+from|get\s+rid\s+of)\s+{_NAME}" + _END, re.I)
_WHEN = re.compile(_PLEASE + rf"when(?:['’]s|\s+(?:does|do|is|are|will))\s+{_NAME}\s+(?:renew|due|bill\s+me|charge\s+me|next\s+due|renewing|get\s+charged|come\s+due|up\s+for\s+renewal)" + _END, re.I)
_PRICE = re.compile(_PLEASE + rf"(?:how\s+much\s+(?:is|does|do|am\s+i\s+paying\s+for|are\s+we\s+paying\s+for|do\s+i\s+pay\s+for)|what(?:['’]s|\s+is)\s+the\s+price\s+of|what\s+does|what\s+do\s+i\s+pay\s+for)\s+{_NAME}(?:\s+cost(?:\s+me)?)?(?:\s+(?:a|per|each|every)\s+(?:month|year))?" + _END, re.I)
_REMIND = re.compile(
    _PLEASE + rf"(?:set\s+a\s+reminder|remind\s+me)\s+(?:(?P<lead>\d{{1,2}}|an?|one|two|three|four|five|six|seven|ten)\s+(?P<lead_unit>days?|weeks?)\s+|the\s+day\s+)?before\s+{_NAME}(?:['’]s)?\s+(?:renews?|renewal(?:\s+date)?|is\s+due|comes\s+due|is\s+charged|charges(?:\s+me)?|bills\s+me|due\s+date)" + _END, re.I)
_PER = r"(?:(?:a|per|each|every)\s+(?:single\s+)?(?:month|year)|monthly|yearly|annually)(?:\s+(?:and|or)\s+(?:(?:a|per|each|every)\s+)?(?:year|month|yearly|monthly|annually))?"
_TOTAL = (
    re.compile(_PLEASE + rf"(?:what|how\s+much)\s+(?:(?:am\s+i|are\s+we)\s+(?:paying|spending)|do\s+(?:i|we)\s+(?:pay|spend))\s+(?:(?:for|on|in)\s+)?(?:all\s+)?(?:(?:my|our)\s+)?(?:{_BILLS}(?:\s+{_PER})?|{_PER}(?:\s+(?:for|on|in)\s+(?:all\s+)?(?:(?:my|our)\s+)?{_BILLS})?)" + _END, re.I),
    re.compile(_PLEASE + rf"(?:how\s+much|what)\s+(?:do|are)\s+(?:all\s+)?(?:my|our)\s+{_BILLS}(?:\s+(?:cost(?:ing)?|add\s+up\s+to|come\s+to))?(?:\s+(?:me|us))?(?:\s+{_PER})?" + _END, re.I),
    re.compile(_PLEASE + rf"(?:what(?:['’]s|\s+is)|show\s+me|give\s+me)\s+(?:my|our|the)\s+(?:total\s+)?(?:monthly|yearly|annual|recurring|subscriptions?)\s+(?:burn|(?:subscriptions?|bills?|recurring)\s+(?:cost|costs|total|spend|spending))(?:\s+rate)?" + _END, re.I),
    re.compile(_PLEASE + rf"what(?:['’]s|\s+is)\s+(?:my|our|the)\s+total\s+(?:for|of|on)\s+(?:all\s+)?(?:(?:my|our)\s+)?{_BILLS}(?:\s+{_PER})?" + _END, re.I),
    re.compile(_PLEASE + rf"(?:add\s+up|total(?:\s+up)?)\s+(?:all\s+)?(?:my|our)\s+{_BILLS}" + _END, re.I),
)
_WINDOW = rf"(?P<window>next\s+month|this\s+month|next\s+week|this\s+week|(?:in|over|within)\s+the\s+next\s+(?:\d{{1,3}}\s+(?:days?|weeks?|months?)|week|month|year)|soon|today|tomorrow|this\s+year|in\s+{_MONTH})"
_UPCOMING = (
    re.compile(_PLEASE + rf"(?:what|which|what(?:['’]s|\s+is)|show\s+me\s+what)\s+(?:is\s+|are\s+|will\s+)?(?:renews?|renewing|up\s+for\s+renewal|going\s+to\s+renew)(?:\s+{_WINDOW})?" + _END, re.I),
    re.compile(_PLEASE + rf"(?:what|which|show\s+me)\s+(?:of\s+)?(?:(?:my|our)\s+)?{_BILLS}\s+(?:is\s+|are\s+|will\s+|do\s+i\s+have\s+)?(?:renews?|renewing|due|coming\s+up|come\s+due|up\s+for\s+renewal)(?:\s+{_WINDOW})?" + _END, re.I),
    re.compile(_PLEASE + rf"(?:(?:do|are)\s+(?:i|we|there)\s+(?:have\s+)?)?any\s+(?:of\s+)?(?:(?:my|our)\s+)?{_BILLS}\s+(?:that\s+(?:are\s+)?)?(?:renew|renewing|due|coming\s+up|up\s+for\s+renewal)(?:\s+{_WINDOW})?" + _END, re.I),
    re.compile(_PLEASE + rf"(?:(?:what|when)\s+(?:is|are|['’]s)|what['’]s|show(?:\s+me)?|list)\s+(?:my|our)\s+(?:next|upcoming)\s+(?:renewals?|{_BILLS})(?:\s+{_WINDOW})?" + _END, re.I),
)
_LIST = re.compile(_PLEASE + rf"(?:(?:what|which)\s+{_BILLS}\s+(?:do\s+(?:i|we)\s+have|am\s+i\s+paying\s+for)|(?:(?:show|list|see|view|open|read)(?:\s+me)?|what\s+are|what(?:['’]s|\s+is)\s+(?:in|on)|what\s+do\s+i\s+have\s+(?:in|on)|let\s+me\s+see)\s+(?:all\s+)?(?:of\s+)?(?:my|our)\s+{_BILLS})" + _END, re.I)
_MIGHT = re.compile(r"\b(?:bill|subscription|membership|insurance|payment|recurring|renew|cancel|unsubscribe|get\s+rid|burn|paying|pay|spend|spending|pause|resume|unpause|restart|reactivate|put|mark|change|update|set|move|correct|fix|went|gone|increased|dropped|raised|now|before|due|cost|price|how\s+much|charge|subs)\w*", re.I)

EXAMPLE = '"Add Netflix to my subscriptions, $15.99 a month, renews on January 5"'
EMPTY = f"You haven't saved any subscriptions or bills yet. To add one, say {EXAMPLE}."


class _Say(Exception):
    """The reply to give when a request can't be carried out as written."""


@dataclass(frozen=True)
class Bill:
    name: str
    amount: Decimal
    currency: str
    every: int
    unit: str
    due_on: date | None = None
    due_day: int = 0  # "the 31st" stays the 31st after a short month
    status: str = "active"
    how_to_cancel: str = ""
    note: str = ""
    id: int = 0
    updated_at: str = ""

    def per_year(self) -> Fraction:
        times = {"week": Fraction(52), "month": Fraction(12), "year": Fraction(1)}[self.unit]
        return Fraction(self.amount) * times / self.every

    def due(self, number: int) -> date:
        assert self.due_on is not None
        if self.unit == "week":
            return self.due_on + timedelta(weeks=number * self.every)
        months = self.due_on.month - 1 + number * self.every * (12 if self.unit == "year" else 1)
        year, month = self.due_on.year + months // 12, months % 12 + 1
        return date(year, month, min(self.due_day or self.due_on.day, calendar.monthrange(year, month)[1]))

    def due_between(self, start: date, end: date) -> list[date]:
        """Every renewal from start to end, both included."""
        if self.due_on is None or self.status != "active":
            return []
        found, number = [], 0
        while (day := self.due(number)) <= end:
            if day >= start:
                found.append(day)
            number += 1
        return found

    def next_due(self, today: date) -> date | None:
        # The longest cycle is 99 years; a year past it always holds one renewal.
        if self.due_on is None:
            return None
        number = 0
        while (day := self.due(number)) < today:
            number += 1
        return day


def enabled() -> bool:
    return flag_env_value(FLAG)


def _today() -> date:
    return datetime.now(ZoneInfo(default_user_timezone())).date()


# ---------------------------------------------------------------- showing


def money(value: Decimal | Fraction, currency: str) -> str:
    exact = Decimal(value.numerator) / Decimal(value.denominator) if isinstance(value, Fraction) else value
    text = f"{exact.quantize(Decimal('0.01'), ROUND_HALF_UP):,}"
    symbol = {"USD": "$", "EUR": "€", "GBP": "£"}.get(currency)
    return f"{symbol}{text}" if symbol else f"{currency} {text}"


def _cycle(bill: Bill) -> str:
    return f"a {bill.unit}" if bill.every == 1 else f"every {bill.every} {bill.unit}s"


def _price(bill: Bill) -> str:
    return f"{money(bill.amount, bill.currency)} {_cycle(bill)}"


def _date(day: date) -> str:
    return f"{day:%B} {day.day}, {day.year}"


def _line(bill: Bill, today: date) -> str:
    due = bill.next_due(today) if bill.status == "active" else None
    return f"- {bill.name}: {_price(bill)}" + (f", renews {_date(due)}" if due else "")


def _totals(bills: list[Bill]) -> str:
    """Exact sums, one per currency: Hearth doesn't convert money."""
    years: dict[str, Fraction] = {}
    for bill in bills:
        years[bill.currency] = years.get(bill.currency, Fraction(0)) + bill.per_year()
    return "; plus ".join(f"{money(year / 12, currency)} a month, which is {money(year, currency)} a year" for currency, year in sorted(years.items(), key=lambda pair: -pair[1]))


# ---------------------------------------------------------------- the table


def _key(name: str) -> str:
    words = re.findall(r"[^\W_]+", re.sub(r"['’]s?\b", "", name).casefold())
    kept = [word for word in words if word not in {"my", "our", "the", "a", "an", "subscription", "subscriptions", "membership", "bill", "bills", "payment", "plan"}]
    return " ".join(kept or words)


class Ledger:
    """One list for each chat. The table is made on first use, so hearth.db is untouched while the flag is off."""

    def __init__(self, data_dir: Path, chat_id: str) -> None:
        self._db, self.chat_id = get_hearth_db(data_dir), str(chat_id)
        with self._db.lock, self._db.conn as conn:
            conn.execute(_SCHEMA)

    def all(self) -> list[Bill]:
        with self._db.lock:
            rows = self._db.conn.execute("SELECT * FROM recurring_bills WHERE chat_id=? ORDER BY name_key", (self.chat_id,)).fetchall()
        return [Bill(row["name"], Decimal(row["amount"]), row["currency"], row["every"], row["unit"], date.fromisoformat(row["due_on"]) if row["due_on"] else None,
                     row["due_day"], row["status"], row["how_to_cancel"], row["note"], row["id"], row["updated_at"]) for row in rows]

    def get(self, number: int) -> Bill | None:
        return next((bill for bill in self.all() if bill.id == number), None)

    def find(self, name: str) -> Bill | None:
        """The bill meant by these words. Raises when more than one fits."""
        key, bills = _key(name), self.all()
        if exact := next((bill for bill in bills if _key(bill.name) == key), None):
            return exact
        wanted = set(key.split())
        close = [bill for bill in bills if wanted and wanted <= set(_key(bill.name).split())]
        if len(close) > 1:
            raise _Say(f"Which one do you mean: {' or '.join(bill.name for bill in close)}?")
        return close[0] if close else None

    def mentioned(self, text: str) -> tuple[Bill, str] | None:
        """The saved bill named in a sentence, and the sentence without it."""
        found = []
        for bill in self.all():
            pattern = re.compile(r"(?<!\w)" + r"\W+".join(map(re.escape, _key(bill.name).split())) + r"(?!\w)", re.I)
            if pattern.search(text):
                found.append((bill, pattern.sub(" ", text, count=1)))
        return max(found, key=lambda pair: len(_key(pair[0].name)), default=None)

    def save(self, bill: Bill) -> None:
        now = datetime.now(timezone.utc).isoformat()
        values = (bill.name, _key(bill.name), str(bill.amount), bill.currency, bill.every, bill.unit, bill.due_on.isoformat() if bill.due_on else "", bill.due_day,
                  bill.status, bill.how_to_cancel, bill.note, now)
        with self._db.lock, self._db.conn as conn:
            if bill.id:
                conn.execute("UPDATE recurring_bills SET name=?, name_key=?, amount=?, currency=?, every=?, unit=?, due_on=?, due_day=?, status=?, how_to_cancel=?, note=?, updated_at=?"
                             " WHERE id=? AND chat_id=?", (*values, bill.id, self.chat_id))
            else:
                conn.execute("INSERT INTO recurring_bills (name, name_key, amount, currency, every, unit, due_on, due_day, status, how_to_cancel, note, updated_at, chat_id)"
                             " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (*values, self.chat_id))

    def delete(self, bill: Bill) -> None:
        with self._db.lock, self._db.conn as conn:
            conn.execute("DELETE FROM recurring_bills WHERE id=? AND chat_id=?", (bill.id, self.chat_id))


# ---------------------------------------------------------------- reading a request


def read_date(text: str, today: date) -> tuple[date, int]:
    """The next day these words mean, and the day of the month to keep."""
    words = re.sub(r"\s+", " ", text.strip().casefold()).removeprefix("the ")
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", words):
            day = date.fromisoformat(words)
            return day, day.day
        if words in {"today", "tomorrow"}:
            day = today + timedelta(days=words == "tomorrow")
            return day, day.day
        if match := re.fullmatch(r"in (\d+) days?", words):
            day = today + timedelta(days=int(match[1]))
            return day, day.day
        if (weekday := _WEEKDAYS.get(words.removeprefix("next ").rstrip("s"))) is not None:
            day = today + timedelta(days=(weekday - today.weekday()) % 7 or 7)
            return day, day.day
        if match := re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?", words):
            month, number = int(match[1]), int(match[2])
            if month != number and month <= 12 and number <= 12:
                raise _Say(f"Is {text.strip()} the {calendar.month_name[month]} {number} or the {calendar.month_name[number]} {month} one? Please write the month's name.")
            if month > 12:
                month, number = number, month
            year = int(match[3]) + (2000 if len(match[3]) == 2 else 0) if match[3] else 0
        elif match := re.match(r"(\d{1,2})(?:st|nd|rd|th)(?: (?:day )?of (?:the|each|every) month)?$", words):
            number = int(match[1])
            if not 1 <= number <= 31:
                raise ValueError(number)
            month = today.month + (min(number, calendar.monthrange(today.year, today.month)[1]) < today.day)
            year, month = (today.year + 1, 1) if month == 13 else (today.year, month)
            return date(year, month, min(number, calendar.monthrange(year, month)[1])), number
        else:
            month = next(_MONTHS[word] for word in re.findall(r"[a-z]+", words) if word in _MONTHS)
            numbers = [int(number) for number in re.findall(r"\d+", words)]
            number, year = numbers[0], numbers[1] if len(numbers) > 1 else 0
        if year:
            return date(year, month, number), number
        for year in range(today.year, today.year + 9):  # February 29 can be years away
            if number <= calendar.monthrange(year, month)[1] and date(year, month, number) >= today:
                return date(year, month, number), number
        raise ValueError(words)
    except (ValueError, OverflowError):
        raise _Say(f"“{text.strip()}” isn't a date I can use. Please write it like January 5.") from None


@dataclass(frozen=True)
class _Fields:
    amount: Decimal | None = None
    currency: str = ""
    every: int = 0
    unit: str = ""
    due_on: date | None = None
    due_day: int = 0
    how_to_cancel: str = ""
    note: str = ""


def _read_cycle(match: re.Match[str]) -> tuple[int, str]:
    if word := match["word"]:
        return _WORDS.get(word.casefold(), (6, "month"))  # what is left means twice a year
    unit = {"wk": "week", "mo": "month", "yr": "year"}.get((match["per"] or match["unit"]).casefold(), (match["per"] or match["unit"]).casefold())
    count = (match["count"] or "1").casefold()
    every = _NUMBERS.get(count) or int(count)
    if not every:
        raise _Say("How often is it charged? For example: every 3 months.")
    return (every * 3, "month") if unit == "quarter" else (every, unit)


def read_fields(text: str, today: date, *, changing: bool = False) -> tuple[_Fields, str]:
    """The price, cycle, date and notes in a request, and the words that are left."""
    found: dict[str, Any] = {}
    for pattern, group, field in ((_NOTE, "note", "note"), (_HOW_TO_CANCEL, "how", "how_to_cancel")):
        if match := pattern.search(text):
            found[field] = " ".join(match[group].split()).strip(" .")[:200]
            text = text[: match.start()]
    date_match = _DATE_RE.search(text) or (_BARE_DATE_RE.search(text) if changing else None)
    if date_match:
        found["due_on"], found["due_day"] = read_date(date_match["date"], today)
        if re.search(r"of\s+(?:each|every)\s+month", date_match["date"], re.I):
            found["every"], found["unit"] = 1, "month"
        text = f"{text[:date_match.start()]} {text[date_match.end():]}"
    if _UNCLEAR_CYCLE.search(text):
        raise _Say("How often is that? Please say it like “every 2 weeks”, “every 2 months” or “twice a year”.")
    prices = [match for match in _PRICE_RE.finditer(text) if match["symbol"] or match["code"] or _CYCLE_RE.match(text[match.end():].lstrip()) or (changing and re.search(r"\bto\s+$", text[: match.start()], re.I))]
    if len(prices) > 1:
        raise _Say("I can save one price at a time. Which one should I start with?")
    if prices:
        [match] = prices
        amount = Decimal(match["number"].replace(",", ""))
        if not 0 < amount <= _MAX_AMOUNT:
            raise _Say("The price has to be more than 0 and at most 1,000,000.")
        found["amount"] = amount
        found["currency"] = _CODES.get((match["code"] or "").casefold()) or _SYMBOLS.get((match["symbol"] or "").upper(), "")
        text = re.sub(r"(?:\b(?:at|for|costing|costs?|(?:it['’]?s|it\s+is)(?:\s+(?:about|around))?|about|around))?[\s(]*$", " ", text[: match.start()], flags=re.I) + " " + text[match.end():]
    if cycle := _CYCLE_RE.search(text):
        found["every"], found["unit"] = _read_cycle(cycle)
        text = f"{text[:cycle.start()]} {text[cycle.end():]}"
    text = re.sub(r"\(\s*\)|(?<=\s)\)|\((?=\s*$)", " ", text)
    return _Fields(**found), re.sub(r"\s+([,.;:])", r"\1", " ".join(text.split())).strip(" ,;.")


def _refuse_secrets(*texts: str) -> None:
    if any(contains_secret(text) or redact_credentials(text) != text for text in texts):
        raise _Say(REFUSE_SECRET)


def _add(ledger: Ledger, text: str, today: date) -> tuple[str, dict[str, Any]] | None:
    if "?" in text or not re.match(_PLEASE + r"(?:(?:add|track|log|record|save|put)\b|new\s+(?:subscription|bill|membership)\s*:|i\s+pay\b.*\b(?:add|track|log|save|put)\s+(?:it|that|this)\b)", text, re.I):
        return None
    try:
        fields, rest = read_fields(text, today)
    except _Say:
        if not re.search(_BILLS, text, re.I):
            return None  # something else to add, such as a calendar event
        raise
    match = next(filter(None, (pattern.match(rest) for pattern in _ADD)), None) or (_ADD_PRICED.match(rest) if fields.amount and fields.unit else None)
    asked = re.match(_PLEASE + r"(?:add|track|log|record|save|put)\b", text, re.I)
    if match is None or not (asked or (fields.amount and fields.unit)):
        return None
    name = re.sub(r"^(?:my|our|the|a|an|for)\s+", "", " ".join(match["name"].split()).strip(" ,;.:\"“”'"), flags=re.I)
    name = re.sub(r"\s+(?:subscription|sub)$", "", name, flags=re.I)
    name = re.sub(r"(?:\s+(?:for|at|is|costs?|and|which|that|it['’]?s))+$", "", name, flags=re.I)
    if not _key(name) or len(name) > 60:
        raise _Say(f"What should I call it? For example: {EXAMPLE}.")
    _refuse_secrets(name, fields.how_to_cancel, fields.note)
    name = name if name != name.lower() else name[0].upper() + name[1:]
    if fields.amount is None:
        raise _Say(f"How much is {name}, and how often? Please say it in one message, such as {EXAMPLE}.")
    if not fields.unit:
        raise _Say(f"How often do you pay {money(fields.amount, fields.currency or 'USD')} for {name}? Please say it in one message, such as {EXAMPLE}.")
    old = next((bill for bill in ledger.all() if _key(bill.name) == _key(name)), None)
    if old and old.status == "active":
        raise _Say(f"{old.name} is already saved at {_price(old)}. To change it, say “change {old.name} to {money(fields.amount, fields.currency or old.currency)} a month”, with the right cycle.")
    bill = Bill(name, fields.amount, fields.currency or "USD", fields.every, fields.unit, fields.due_on, fields.due_day, "active", fields.how_to_cancel, fields.note, old.id if old else 0)
    return "add", {"bill": _pack(bill), "was": old.updated_at if old else ""}


def _change(ledger: Ledger, text: str, today: date) -> tuple[str, dict[str, Any]] | None:
    if not _CHANGE.search(text) or _OTHER_TOOLS.search(re.split(_NOTE, re.split(_HOW_TO_CANCEL, text)[0])[0]):
        return None
    if (named := ledger.mentioned(text)) is None:
        return None
    bill = named[0]
    fields, rest = read_fields(named[1], today, changing=True)
    # Every other word must belong to a change like this, or the sentence is about something else.
    if not any((fields.amount, fields.unit, fields.due_on, fields.how_to_cancel, fields.note)) or not set(re.findall(r"[a-z]+", rest.casefold())) <= _CHANGE_WORDS:
        return None
    _refuse_secrets(fields.how_to_cancel, fields.note)
    new = Bill(bill.name, fields.amount or bill.amount, fields.currency or bill.currency, fields.every or bill.every, fields.unit or bill.unit, fields.due_on or bill.due_on,
               fields.due_day or bill.due_day, bill.status, fields.how_to_cancel or bill.how_to_cancel, fields.note or bill.note, bill.id)
    if _pack(new) == _pack(bill):
        raise _Say(f"{bill.name} is already saved that way: {_price(bill)}.")
    return "change", {"bill": _pack(new), "was": bill.updated_at, "before": _pack(bill)}


def _status(ledger: Ledger, text: str) -> tuple[str, dict[str, Any]] | None:
    wanted = next(((status, match) for status, pattern in _STATUS if (match := pattern.match(text))), None)
    if match := _MARK.match(text):
        wanted = ({"canceled": "cancelled"}.get(match["status"].casefold(), match["status"].casefold()), match)
    if wanted is None or (bill := ledger.find(wanted[1]["name"])) is None:
        return None
    if bill.status == wanted[0]:
        raise _Say(f"{bill.name} is already marked as {bill.status}.")
    return "status", {"bill": _pack(bill) | {"status": wanted[0]}, "was": bill.updated_at}


def _remind(ctx: TurnContext, ledger: Ledger, text: str, today: date) -> tuple[str, dict[str, Any]] | None:
    if (match := _REMIND.match(text)) is None or (bill := ledger.find(match["name"])) is None:
        return None
    if not nb_reminders_enabled() or get_reminder_service(ctx.settings) is None:
        raise _Say("Reminders are turned off, so I can't add one.")
    if bill.status != "active":
        raise _Say(f"{bill.name} is marked as {bill.status}, so there is no renewal to remind you about.")
    if (due := bill.next_due(today)) is None:
        raise _Say(f"I don't know when {bill.name} renews. Tell me first, such as “change {bill.name} renewal date to January 5”.")
    lead = (match["lead"] or "1").casefold()
    days = (_NUMBERS.get(lead) or (1 if lead == "an" else int(lead))) * (7 if (match["lead_unit"] or "").casefold().startswith("week") else 1)
    when = datetime.combine(due - timedelta(days=days), datetime.min.time().replace(hour=_REMIND_HOUR), ZoneInfo(default_user_timezone()))
    if when <= datetime.now(timezone.utc):
        raise _Say(f"{bill.name} renews on {_date(due)}, so {days} day{'s' * (days != 1)} before has already passed. Please ask for a shorter time.")
    return "remind", {"name": bill.name, "due": due.isoformat(), "at": when.isoformat(), "price": _price(bill)}


# ---------------------------------------------------------------- answers


def _window(words: str, today: date) -> tuple[date, date, str]:
    words = " ".join((words or "soon").casefold().split())
    month_end = date(today.year, today.month, calendar.monthrange(today.year, today.month)[1])
    if words in {"today", "tomorrow"}:
        day = today + timedelta(days=words == "tomorrow")
        return day, day, words
    if words == "this month":
        return today, month_end, "in the rest of this month"
    if words == "this year":
        return today, date(today.year, 12, 31), "in the rest of this year"
    if words == "next month":
        start = month_end + timedelta(days=1)
        return start, date(start.year, start.month, calendar.monthrange(start.year, start.month)[1]), f"in {start:%B %Y}"
    if words in {"this week", "next week"}:
        monday = today - timedelta(days=today.weekday()) + timedelta(days=7 * (words == "next week"))
        return max(today, monday), monday + timedelta(days=6), "in the rest of this week" if words == "this week" else "next week"
    if match := re.search(r"next (?:(\d+) )?(day|week|month|year)", words):
        days = min(int(match[1] or 1) * {"day": 1, "week": 7, "month": 30, "year": 365}[match[2]], 3650)
        return today, today + timedelta(days=days), f"in the next {days} days"
    if words.startswith("in "):
        month = _MONTHS[words[3:].rstrip(".")]
        year = today.year + (month < today.month)
        return max(today, date(year, month, 1)), date(year, month, calendar.monthrange(year, month)[1]), f"in {calendar.month_name[month]} {year}"
    return today, today + timedelta(days=_SOON_DAYS), f"in the next {_SOON_DAYS} days"


def _upcoming(bills: list[Bill], words: str, today: date) -> str:
    start, end, said = _window(words, today)
    due = sorted((day, bill.name, bill) for bill in bills for day in bill.due_between(start, end))
    active = [bill for bill in bills if bill.status == "active"]
    undated = [bill.name for bill in active if bill.due_on is None]
    lines = [f"Nothing renews {said}."]
    if due:
        sums: dict[str, Decimal] = {}
        for _day, _name, bill in due:
            sums[bill.currency] = sums.get(bill.currency, Decimal(0)) + bill.amount
        lines = [f"Renewing {said}: {' plus '.join(money(value, currency) for currency, value in sums.items())} in all.",
                 *(f"- {_date(day)}: {name}, {money(bill.amount, bill.currency)}" for day, name, bill in due[:40])]
        if len(due) > 40:
            lines.append(f"- and {len(due) - 40} more")
    if undated:
        lines.append(f"I don't have a renewal date for {', '.join(undated)}.")
    return "\n".join(lines)


def _burn(bills: list[Bill], today: date) -> str:
    active = [bill for bill in bills if bill.status == "active"]
    resting = [f"{bill.name} ({bill.status})" for bill in bills if bill.status != "active"]
    if not active:
        return f"You have no active subscriptions or bills. Not counted: {', '.join(resting)}."
    lines = [f"You're paying {_totals(active)}."]
    for bill in sorted(active, key=lambda one: -one.per_year()):
        lines.append(f"- {bill.name}: {_price(bill)}" + ("" if (bill.every, bill.unit) == (1, "month") else f" ({money(bill.per_year() / 12, bill.currency)} a month)"))
    if any(bill.unit == "week" for bill in active):
        lines.append("Weekly bills are counted as 52 weeks a year.")
    if resting:
        lines.append(f"Not counted: {', '.join(resting)}.")
    return "\n".join(lines)


def _listing(bills: list[Bill], today: date) -> str:
    active = [bill for bill in bills if bill.status == "active"]
    lines = ["Your subscriptions and bills:", *(_line(bill, today) for bill in active)]
    lines += [f"- {bill.name}: {bill.status} (was {_price(bill)})" for bill in bills if bill.status != "active"]
    return "\n".join([*lines, *([f"Active total: {_totals(active)}."] if active else [])])


def _checklist(bill: Bill, today: date) -> str:
    if bill.status == "cancelled":
        return f"{bill.name} is already marked as cancelled."
    due = bill.next_due(today)
    steps = [
        f"Cancel it: {bill.how_to_cancel}." if bill.how_to_cancel else "Find the cancel page, usually under Account or Billing on their site. If you signed up through an app store, cancel there.",
        *([f"Do it before {_date(due)}, when it renews. Some companies want a few days' notice."] if due else ["Check when it next renews, and cancel before that day."]),
        "Save anything you want to keep, such as files or watch history.",
        "Get a confirmation email or number, and keep it.",
        "Check your next card statement for another charge.",
        f"Tell me “I cancelled {bill.name}”, and I'll stop counting it.",
    ]
    saved = f"That saves {money(bill.per_year() / 12, bill.currency)} a month, or {money(bill.per_year(), bill.currency)} a year."
    return "\n".join([f"I can't cancel {bill.name} for you, but here is what to do:", *(f"{number}. {step}" for number, step in enumerate(steps, 1)), saved])


def _answer(ledger: Ledger, text: str, today: date) -> str | None:
    from hearth_nb.money_admin import money_admin_enabled, parse_money_admin_intent

    bills = ledger.all()
    upcoming = next(filter(None, (pattern.match(text) for pattern in _UPCOMING)), None)
    general = upcoming or any(pattern.match(text) for pattern in _TOTAL) or _LIST.match(text)
    if general or (parse_money_admin_intent(text) == "subscriptions"):
        if money_admin_enabled() and (not bills or parse_money_admin_intent(text)):
            return None  # the mail scan answers this one
        if not bills:
            return EMPTY
        if upcoming:
            return _upcoming(bills, upcoming["window"], today)
        return _burn(bills, today) if any(pattern.match(text) for pattern in _TOTAL) else _listing(bills, today)
    if not bills:
        return None
    if (match := _WHEN.match(text)) and (bill := ledger.find(match["name"])):
        if bill.status != "active":
            return f"{bill.name} is marked as {bill.status}, so it has no next renewal."
        due = bill.next_due(today)
        return f"{bill.name} renews on {_date(due)}, for {money(bill.amount, bill.currency)}." if due else f"I don't have a renewal date for {bill.name}. It's {_price(bill)}."
    if (match := _PRICE.match(text)) and (bill := ledger.find(match["name"])):
        year = "" if (bill.every, bill.unit) == (1, "year") else f", which is {money(bill.per_year(), bill.currency)} a year"
        return f"{bill.name} is {_price(bill)}{year}." + (f" It's marked as {bill.status}." if bill.status != "active" else "")
    if (match := _CANCEL.match(text)) and (bill := ledger.find(match["name"])):
        return _checklist(bill, today)
    return None


# ---------------------------------------------------------------- the turn and the yes


def should_run(ctx: TurnContext) -> bool:
    text = ctx.user_text.strip()
    return bool(enabled() and ctx.user_id and not scheduled_run_active() and ctx.model_user_text is None and ctx.doc_view is None and not ctx.file_context
                and len(text) <= 300 and "\n" not in text and _MIGHT.search(text))


def handle_turn(ctx: TurnContext) -> str | None:
    """The reply, or None when the message is about something else."""
    text, today = " ".join(ctx.user_text.split()), _today()
    try:
        ledger = Ledger(Path(ctx.settings.data_dir), str(ctx.chat_id))
        proposal = _remind(ctx, ledger, text, today) or _add(ledger, text, today) or _change(ledger, text, today) or _status(ledger, text)
        if proposal is None and (match := _REMOVE.match(text)):
            if (bill := ledger.find(match["name"])) is None:
                return f"I don't have {match['name']} in your subscriptions and bills. Nothing was changed."
            proposal = "delete", {"bill": _pack(bill), "was": bill.updated_at}
        if proposal is None:
            return _answer(ledger, text, today)
    except _Say as reply:
        return str(reply)
    except sqlite3.Error:
        return "I couldn't open your subscriptions and bills just now. Nothing was changed."
    from hearth_nb.channels.telegram_approvals import approval_gate_for

    ctx.approval_gate = gate = ctx.approval_gate or approval_gate_for(ctx.settings)
    register_bills_executor(gate, ctx.settings)
    kind, payload = proposal
    return gate.request(str(ctx.chat_id), action_type=BILLS_LEDGER_ACTION, impact=ImpactTag.DESTRUCTIVE if kind == "delete" else ImpactTag.OUTBOUND, summary="", user_id=ctx.user_id,
                        payload={"kind": kind, **payload})


def _pack(bill: Bill) -> dict[str, Any]:
    return {"id": bill.id, "name": bill.name, "amount": str(bill.amount), "currency": bill.currency, "every": bill.every, "unit": bill.unit,
            "due_on": bill.due_on.isoformat() if bill.due_on else "", "due_day": bill.due_day, "status": bill.status, "how_to_cancel": bill.how_to_cancel, "note": bill.note}


def _unpack(data: dict[str, Any]) -> Bill:
    return Bill(**{**data, "amount": Decimal(data["amount"]), "due_on": date.fromisoformat(data["due_on"]) if data["due_on"] else None})


def _details(bill: Bill) -> list[str]:
    due = bill.next_due(_today())
    return [f"- Price: {_price(bill)}", f"- Next renewal: {_date(due) if due else 'not known'}", *([f"- How to cancel: {bill.how_to_cancel}"] if bill.how_to_cancel else []),
            *([f"- Note: {bill.note}"] if bill.note else [])]


def approval_summary(payload: dict[str, Any]) -> str:
    kind = payload["kind"]
    if kind == "remind":
        return f"Add a reminder for {_when(payload)}: {_reminder_text(payload)}"
    bill = _unpack(payload["bill"])
    if kind == "add":
        return "\n".join([f"Add {bill.name} to your subscriptions and bills:", *_details(bill)])
    if kind == "change":
        before, after = _details(_unpack(payload["before"])), _details(bill)
        return "\n".join([f"Change {bill.name} in your subscriptions and bills:", *(f"{line} (was {old[0]})" if (old := [b.split(': ', 1)[1] for b in before if b.split(': ')[0] == line.split(': ')[0]]) else line
                                                                               for line in after if line not in before)])
    if kind == "delete":
        return f"Delete {bill.name} ({_price(bill)}) from your subscriptions and bills. This doesn't cancel it with the company."
    return f"Mark {bill.name} as {bill.status} in your subscriptions and bills. This only changes my list: it doesn't contact the company."


def _when(payload: dict[str, Any]) -> str:
    when = datetime.fromisoformat(payload["at"])
    return f"{when:%A}, {_date(when.date())} at {when.hour % 12 or 12}:{when:%M %p}"


def _reminder_text(payload: dict[str, Any]) -> str:
    return f"{payload['name']} renews on {_date(date.fromisoformat(payload['due']))} ({payload['price']})"


def register_bills_executor(gate: ApprovalGate, settings: Any) -> None:
    def execute(payload: dict[str, Any]) -> str:
        if not enabled() or scheduled_run_active():
            return "The subscriptions and bills list is turned off. I didn't change anything."
        try:
            return _add_reminder(payload) if payload["kind"] == "remind" else _write(payload)
        except sqlite3.Error:
            return "I couldn't save that. Nothing was changed."

    def _write(payload: dict[str, Any]) -> str:
        ledger, bill, kind = Ledger(Path(settings.data_dir), payload["_hearth_chat_id"]), _unpack(payload["bill"]), payload["kind"]
        now = ledger.get(bill.id) if bill.id else next((one for one in ledger.all() if _key(one.name) == _key(bill.name)), None)
        if (now.updated_at if now else "") != payload["was"]:
            return f"{bill.name} was changed after you asked, so I left it alone. Please ask again."
        if kind == "delete":
            ledger.delete(bill)
            return f"Deleted {bill.name} from your subscriptions and bills."
        ledger.save(bill)
        active = [one for one in ledger.all() if one.status == "active"]
        total = f" You're now paying {_totals(active)}." if active else " Nothing on your list is active now."
        done = {"add": f"Added {bill.name}: {_price(bill)}.", "change": f"Updated {bill.name}: {_price(bill)}."}.get(kind, f"Marked {bill.name} as {bill.status}.")
        tip = f"\nTo hear about it first, say “remind me 3 days before {bill.name} renews”." if kind == "add" and bill.due_on and nb_reminders_enabled() else ""
        return done + total + tip

    def _add_reminder(payload: dict[str, Any]) -> str:
        when, service = datetime.fromisoformat(payload["at"]), get_reminder_service(settings)
        if service is None:
            return "Reminders are turned off. I didn't add one."
        if when <= datetime.now(timezone.utc):
            return "That reminder time has already passed, so I didn't add it."
        # Straight from this thread: it is the bot's own loop, which has to hold the timer.
        chat_id = payload["_hearth_chat_id"]
        return service.create_now(chat_id=chat_id, source_message_id=f"bill:{chat_id}:{payload['name']}:{payload['at']}", text=_reminder_text(payload),
                                  due=ParsedDue(when.astimezone(timezone.utc), _when(payload)), tz=default_user_timezone())[1]

    gate.register_executor(BILLS_LEDGER_ACTION, execute)
