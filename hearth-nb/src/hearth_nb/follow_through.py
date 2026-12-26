"""Sender-scoped open items and explicitly scheduled one-time reminders."""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import httpx
from nanobot.cron.service import CronService
from nanobot.cron.types import CronJob, CronPayload, CronSchedule
from telegram.error import BadRequest, NetworkError

from hearth_nb.goals import _transaction
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.store.db import get_hearth_db
from hearth_nb.thread_history import ThreadHistory

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings
    from hearth_nb.turn.context import TurnContext

FLAG = "HEARTH_NB_FOLLOW_THROUGH_ENABLED"
_LOG = logging.getLogger(__name__)
_LIST = re.compile(
    r"what(?:'s| is| remains) (?:still )?(?:open|outstanding)"
    r"|(?:list|show)(?: me)? (?:my |the )?(?:open items|follow[ -]?ups)"
    r"|do i have (?:any )?(?:open items|follow[ -]?ups)", re.I,
)
_ADD = re.compile(
    r"remind me(?: to| (?P<reminder_time>.+?) to) follow[ -]?up (?:on|with|about) (?P<reminder>.+)"
    r"|follow[ -]?up (?:on|with|about) (?P<follow_up>.+)"
    r"|(?:track|save|add|keep open) (?:an? )?(?:follow[ -]?up|open item)[ :]+(?P<item>.+)"
    r"|(?:i'll|i will) (?P<deferred>(?:check|ask|look|find|review|call|email|follow up) .+?) later", re.I,
)
_EDIT = re.compile(r"(close|resolve|snooze|remind me (?:about|to follow up on)) (?:the )?"
                   r"(?:(?:open item|item|follow[ -]?up)(?: (?:on|about))? #?(.+)|#(\d+.*))", re.I)
_DAY = r"today|tomorrow|(?:next )?(?:mon|tues|wednes|thurs|fri|satur|sun)day"
_ISO_DAY = r"\d{4}-\d{2}-\d{2}"
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?"
    r"|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
# Recognize the start of a calendar date so its clock is never detached on its own.
_MONTH_DAY = rf"(?:{_MONTH}\s+\d{{1,2}}|\d{{1,2}}\s+{_MONTH})"
_CLOCK = r"([0-9]{1,2})(?::([0-9]{2}))?\s*(am|pm)?"
_DURATION = re.compile(r"(?:for|in) ([0-9]{1,5})\s*(minute|hour|day|week)s?", re.I)
_CLOCK_DAY = rf"\s+(?:on\s+)?({_DAY})"
_LOCAL_TIME = re.compile(rf"(?:({_DAY})\s+)?(?:at\s+)?{_CLOCK}(?:{_CLOCK_DAY})?", re.I)
_TIME_START = re.compile(
    rf"\s+(?=(?:(?:until|on|at|by|for)\s+)?(?:{_ISO_DAY}|{_DAY}|{_MONTH_DAY})\b"
    rf"|{_DURATION.pattern}\b|at\s+{_CLOCK}(?:{_CLOCK_DAY})?$)", re.I,
)
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_QUESTION = re.compile(r"^(?:(?:can|could|would) you )?(?:what|which|when|where|who|why|how|"
                       r"tell me|find out|check|confirm|verify|look up|search)\b", re.I)
_UNANSWERED = re.compile(
    r"(?:i (?:could not|couldn't|cannot|can't|was unable to)\s+"
    r"(?:find|verify|confirm|determine|answer|check|tell|look up|finish|complete)"
    r"|i (?:don't|do not) (?:yet )?(?:know|have (?:enough|an answer|access))"
    r"|i(?: am|'m) not sure|i(?: will|'ll) (?=.*\blater\b)(?:check|look into|find out|follow up))\b(.*)", re.I,
)
_CLAUSE_BREAK = re.compile(r"[.!?;]+(?:\s+|$)|\n+|[:,—]\s+|\s+(?:and|but|however|although)\s+", re.I)
_SCOPE_FILLER = set("it at all this that right now yet later time question information details exact exactly".split())
_ADVICE = re.compile(r"^(?:try|consider)\s+\w+ing\b", re.I)
# A relative or participial clause can attach the time to the item. Treat
# ambiguous postnominal modifiers as part of the title unless the time is set apart.
_ITEM_CLAUSE = re.compile(
    r"\s(?:that|which|who|where|when)\b"
    r"|\b(?!(?:the|a|an|my|our|your|this|these|those)\b)\w+\s+(?:[a-z]{2,}(?:ing|ed)|held)\b"
    r"|\b(?:due|(?:re)?scheduled|booked|planned|set(?: for|$)|expir(?:es?|ed|ing)|start(?:s|ed|ing)?"
    r"|set to (?:take place|occur|happen|be held)"
    r"|set to begin(?=$|\s+(?:on|at|in|by|for|from|next|this|tomorrow|today)\b)|set to (?:begin|start) with\s+\w+"
    r"|end(?:s|ed|ing)?|clos(?:es?|ing)|opens|opened|opening|(?:is|are|was|were|will)\s+\w+)\b", re.I,
)
_SET_DISCOURSE_SUFFIX = re.compile(r"\bset to start with,?$", re.I)
_SET_DISCOURSE_ITEM = re.compile(
    r"(?:(?:the|a|my|your|our|this|that)\s+)?chess\s+set to (?:begin with|(?:begin|start) from scratch),?", re.I,
)
_EXPLICIT_DAY = re.compile(r"\b(?:on|today|tomorrow|next|this|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", re.I)
_PRIVATE_CHAT = re.compile(r"[1-9][0-9]*")
_REMINDER_QUOTE = re.compile(r"Follow-through reminder: Item ([1-9][0-9]{0,18}) — (?P<title>.+)\."
                             r"(?:\n\nWant me to remind you again tomorrow at 9:00 AM\?)?")
_NOT_DONE = r"(?:done|finished|complete|resolved)"
_NO_ANSWER_OR_UPDATE = r"i (?:still )?(?:have no|(?:don't|do not) have an?) (?:answer|update)(?: yet)?"
_ITEM_STATUS = (
    rf"it(?:(?:'s| is) (?:still )?not | isn't ){_NOT_DONE}(?: yet)?"
    r"|i (?:still )?(?:haven't|have not) (?:yet )?(?:done|finished|completed|resolved) (?:it|that)(?: yet)?"
    r"|still working on it"
)
_OPEN_RESPONSE = re.compile(
    rf"{_ITEM_STATUS}|not yet|(?:still )?not {_NOT_DONE}(?: yet)?"
    r"|still (?:open|pending)|no (?:answer|update)(?: yet)?|no idea|not an answer"
    r"|i (?:don't|do not) know(?: yet)?|i(?:'m| am) not sure(?: yet)?"
    r"|i (?:haven't|have not) (?:checked (?:it|that)|heard back)(?: yet)?"
    rf"|{_NO_ANSWER_OR_UPDATE}"
    r"|i (?:can't|cannot) answer(?: that)?(?: yet)?|that(?:'s| is) not an answer", re.I,
)
_AWAITING_REPLY = re.compile(
    r"(?:i(?:'m| am) waiting (?:on|for) (?:the landlord|(?P<generic>a reply)),? so"
    r"|the landlord (?:hasn't|has not) replied\.)\s+"
    rf"{_NO_ANSWER_OR_UPDATE}", re.I,
)
_LANDLORD_ITEM = re.compile(
    r"\b(?:landlords?|apartment|tenan(?:t|cy)|lease\s+(?:renewal|agreement|terms)"
    r"|rent|rental\s+(?:property|unit))\b", re.I,
)
_RESPONSE_CLAUSE_BREAK = re.compile(
    rf"(?:{_CLAUSE_BREAK.pattern})(?:(?:and|but|so)\s+)?|\s+(?:because|so)\s+", re.I,
)


def _is_open_response(text: str, item_title: str) -> bool:
    if text.casefold() == "no":
        return True
    # In a longer reply, an initial "no" needs a status of its own.
    text = re.sub(r"^no[,!.;:]\s*", "", text, flags=re.I)
    if awaiting := _AWAITING_REPLY.fullmatch(text):
        return awaiting["generic"] is not None or bool(_LANDLORD_ITEM.search(item_title))
    first, *later = _RESPONSE_CLAUSE_BREAK.split(text)
    if _OPEN_RESPONSE.fullmatch(first.strip()):
        return True
    # Later clauses need a status tied to the item. Bare uncertainty can concern another topic.
    return any(re.fullmatch(_ITEM_STATUS, clause.strip(), re.I) for clause in later)


def _leaves_open(question: str, reply: str) -> bool:
    from hearth_nb.web_turn_reply import _NOT_GROUNDED_REPLY, search_key_terms

    if reply.strip() == _NOT_GROUNDED_REPLY:
        return True
    asked = {word[:4] for word in search_key_terms(question)}
    uncertain = False
    for clause in filter(None, map(str.strip, _CLAUSE_BREAK.split(reply.replace("’", "'")))):
        if match := _UNANSWERED.fullmatch(clause):
            if {word[:4] for word in search_key_terms(match[1]) - _SCOPE_FILLER} - asked:
                return False
            uncertain = True
        elif not _ADVICE.match(clause):
            return False
    return uncertain


def enabled() -> bool:
    return os.getenv(FLAG, "").strip().casefold() in {"1", "true", "yes", "on"}


@contextmanager
def _store(data_dir: Path) -> Iterator[sqlite3.Connection]:
    with _transaction(get_hearth_db(data_dir)) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS follow_through_items (
            id INTEGER PRIMARY KEY, chat TEXT NOT NULL, user_id TEXT NOT NULL, title TEXT NOT NULL,
            title_key TEXT NOT NULL, closed INTEGER NOT NULL DEFAULT 0, snoozed_until INTEGER,
            remind_at INTEGER, UNIQUE(chat, user_id, title_key))""")
        conn.execute("CREATE TABLE IF NOT EXISTS follow_through_user_turns ("
                     "chat TEXT NOT NULL, user_id TEXT NOT NULL, source TEXT NOT NULL, PRIMARY KEY(chat, user_id, source))")
        conn.execute("""CREATE TABLE IF NOT EXISTS follow_through_responses (
            item_id INTEGER NOT NULL REFERENCES follow_through_items(id), response TEXT NOT NULL,
            recorded_at INTEGER NOT NULL)""")
        yield conn


def _title(text: str) -> str:
    return " ".join(redact_secrets(text).split()).rstrip(".!?")[:180].strip()


def _label(row: sqlite3.Row) -> str:
    return f"Item {row['id']} — {row['title']}"


def _due(phrase: str, now: float, tz: ZoneInfo) -> int | None:
    from hearth_nb.reminders.runtime import ParsedDue, resolve_due_time

    phrase = re.sub(r"^(?:on|until|by) ", "", phrase.casefold())
    if match := _DURATION.fullmatch(phrase):
        seconds = timedelta(**{match[2] + "s": int(match[1])}).total_seconds()
        return int((now + seconds) * 1000) if seconds else None
    phrase = phrase.removeprefix("for ")
    if match := _LOCAL_TIME.fullmatch(phrase):
        base = datetime.fromtimestamp(now, tz)
        day, hour_text, minute_text, period, trailing_day = match.groups()
        if day and trailing_day:
            return None
        day = day or trailing_day
        hour, minute = int(hour_text), int(minute_text or 0)
        if minute > 59 or (period and not 1 <= hour <= 12) or hour > 23:
            return None
        if period:
            hour = hour % 12 + (12 if period == "pm" else 0)
        if day in {None, "today", "tomorrow"}:
            offset = int(day == "tomorrow")
        else:
            weekday = _WEEKDAYS.index(day.removeprefix("next ")[:3])
            offset = (weekday - base.weekday()) % 7 or 7
        local = base.replace(hour=hour, minute=minute, second=0, microsecond=0) + timedelta(days=offset)
        if day is None and local.timestamp() <= now:
            local += timedelta(days=1)
        timestamp = local.timestamp()
    else:
        iso = phrase.upper() if re.match(rf"^{_ISO_DAY}[t ]\d{{2}}:\d{{2}}", phrase) else None
        parsed = resolve_due_time(user_text="", due_iso=iso, tz_name=tz.key)
        timestamp = parsed.due_at_utc.timestamp() if isinstance(parsed, ParsedDue) else now
    return int(timestamp * 1000) if timestamp > now else None


def _time_label(due_ms: int, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(due_ms / 1000, tz).strftime("%a %b %d at %I:%M %p %Z")


def _record_response(ctx: TurnContext, quote: re.Match[str]) -> str:
    with _store(ctx.settings.data_dir) as conn:
        row = conn.execute(
            "SELECT * FROM follow_through_items WHERE id=? AND chat=? AND user_id=? AND closed=0",
            (quote[1], ctx.chat_id, ctx.user_id),
        ).fetchone()
        if row is None or quote[0].partition("\n")[0] != f"Follow-through reminder: {_label(row)}.":
            return "I couldn't find that open item."
        if ctx.source_message_id and not conn.execute(
            "INSERT OR IGNORE INTO follow_through_user_turns VALUES (?, ?, ?)",
            (ctx.chat_id, ctx.user_id, ctx.source_message_id),
        ).rowcount:
            return "I already recorded that response."
        conn.execute(
            "INSERT INTO follow_through_responses(item_id, response, recorded_at) VALUES (?, ?, ?)",
            (row["id"], redact_secrets(ctx.user_text.strip()), int(time.time() * 1000)),
        )
    return f"Recorded your response. Still open: {_label(row)}."


class FollowThroughHistory(ThreadHistory):
    """Observe the existing completed-turn callback while delegating history storage."""

    def __init__(self, ctx: TurnContext) -> None:
        self.history, self.data_dir = ctx.history, ctx.settings.data_dir
        self.owner = (ctx.chat_id, ctx.user_id)

    def messages(self, available_chars: int, *, system_prompt: str | None = None) -> list[dict[str, str]]:
        return self.history.messages(available_chars, system_prompt=system_prompt) if self.history else []

    def replay_contains_untrusted(self, available_chars: int) -> bool:
        return self.history is not None and self.history.replay_contains_untrusted(available_chars)

    def forget(self) -> None:
        if self.history is not None:
            self.history.forget()

    def append(
        self, user_text: str, reply: str, *, tool_outputs: Sequence[str] | None = None, untrusted: bool = False,
    ) -> None:
        if self.history is not None:
            self.history.append(user_text, reply, tool_outputs=tool_outputs, untrusted=untrusted)
        if (untrusted or not (user_text.rstrip().endswith("?") or _QUESTION.match(user_text))
                or not _leaves_open(user_text, reply) or not (title := _title(user_text))):
            return
        try:
            with _store(self.data_dir) as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO follow_through_items(chat, user_id, title, title_key) VALUES (?, ?, ?, ?)",
                    (*self.owner, title, title.casefold().removeprefix("the ")),
                )
        except (OSError, sqlite3.Error):
            _LOG.warning("Could not save an unanswered question")


def reply_for_turn(ctx: TurnContext) -> str | None:
    if not enabled():
        return None
    from hearth_nb.reminders.runtime import default_user_timezone
    from hearth_nb.send_turn import in_media_caption_turn

    if in_media_caption_turn():
        return None
    text = ctx.user_text.strip().replace("’", "'").rstrip(".!?")
    text = re.sub(r"^(?:please\s+|(?:can|could|would) you\s+)", "", text, flags=re.I)
    add, listing, edit = _ADD.fullmatch(text), _LIST.fullmatch(text), _EDIT.fullmatch(text)
    response_to = _REMINDER_QUOTE.fullmatch(ctx.reply_target_text or "")
    if response_to and not _is_open_response(text, response_to["title"]):
        response_to = None
    if not (ctx.user_id or "").strip():
        return "I need to know who's asking to access open items." if add or listing or edit or response_to else None
    if ctx.trace_channel == "telegram" and not _PRIVATE_CHAT.fullmatch(ctx.chat_id):
        return "Use a private Telegram chat to manage open items." if add or listing or edit or response_to else None
    if response_to:
        try:
            return _record_response(ctx, response_to)
        except (OSError, sqlite3.Error):
            _LOG.warning("Could not record an open-item response")
            return "I couldn't record your response. Please try again."
    if not (add or listing or edit):
        ctx.history = FollowThroughHistory(ctx)
        return None

    action, value = "list", ""
    if edit:
        action, value = edit[1].lower().split()[0], edit[2] or edit[3]
    elif add:
        action, value = "add", add[add.lastgroup]

    timed = action in {"snooze", "remind"} or bool(add and add["reminder"])
    subject, phrase = value, (add["reminder_time"] or "") if add else ""
    if (
        not phrase and (timed or (add and (add["follow_up"] or add["item"])))
        and (starts := list(_TIME_START.finditer(value)))
    ):
        separated = next((m for m in starts if value[:m.start()].endswith(",")), None)
        start = separated or starts[0]
        prefix = value[:start.start()].strip()
        # Ignore discourse suffixes while still checking the rest of the title for event clauses.
        descriptive = not _SET_DISCOURSE_ITEM.fullmatch(prefix) and _ITEM_CLAUSE.search(
            _SET_DISCOURSE_SUFFIX.sub("", prefix),
        )
        if timed and not separated and descriptive:
            return "When should I remind you? Put a comma before the reminder time."
        candidate = value[start.end():]
        # Deadlines and durations of the task itself do not imply a reminder.
        if timed or (
            (separated or (add["follow_up"] and not descriptive))
            and not candidate.casefold().startswith(("by ", "for ", "until "))
            and not (descriptive and candidate.casefold().startswith("at ") and not (separated and _EXPLICIT_DAY.search(candidate)))
        ):
            subject, phrase = prefix.rstrip(",").rstrip(), candidate

    now = time.time()
    tz = ZoneInfo(default_user_timezone() if phrase else "UTC")
    due = _due(phrase, now, tz) if phrase else None
    if phrase and due is None and not timed:
        subject, phrase = value, ""
    if action == "add" and subject.casefold() in {"this", "it", "that"}:
        subject = ctx.reply_target_text or ""
    if action == "add" and not _title(subject):
        return "What should I keep open? Give it a name or reply to the relevant message."

    if due is None and (action in {"snooze", "remind"} or phrase):
        return "What future time should I use? For example, tomorrow at 9 am."
    scheduler = _scheduler if _scheduler and _scheduler.data_dir == ctx.settings.data_dir else None
    if due is not None and action != "snooze" and (ctx.trace_channel != "telegram" or scheduler is None):
        return "Set a reminder from the Telegram chat where you want to receive it."

    try:
        with _store(ctx.settings.data_dir) as conn:
            reply, row = _apply(conn, ctx, action, subject, due, now, tz)
        if row is not None and scheduler is not None:
            scheduler.arm(row)
        return reply
    except (OSError, sqlite3.Error):
        _LOG.warning("Could not update open items")
        return "I couldn't access your open items. Please try again."


def _apply(
    conn: sqlite3.Connection, ctx: TurnContext, action: str, subject: str, due: int | None, now: float, tz: ZoneInfo,
) -> tuple[str, sqlite3.Row | None]:
    owner = (ctx.chat_id, ctx.user_id)
    if action == "list":
        rows = conn.execute(
            "SELECT * FROM follow_through_items WHERE chat=? AND user_id=? AND closed=0 "
            "AND coalesce(snoozed_until, 0)<=? ORDER BY id", (*owner, int(now * 1000)),
        ).fetchall()
        return ("\n".join(["Open items", *map(_label, rows)]) if rows else "You have no open items."), None

    if ctx.source_message_id and not conn.execute(
        "INSERT OR IGNORE INTO follow_through_user_turns VALUES (?, ?, ?)", (*owner, ctx.source_message_id)
    ).rowcount:
        return "I already processed that open-item request.", None

    title = _title(subject)
    key = title.casefold().removeprefix("the ")
    if action == "add":
        row = conn.execute(
            "INSERT INTO follow_through_items(chat, user_id, title, title_key, remind_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(chat, user_id, title_key) DO UPDATE SET closed=0, snoozed_until=NULL, "
            "remind_at=coalesce(excluded.remind_at, remind_at) RETURNING *", (*owner, title, key, due),
        ).fetchone()
        confirmation = f"Kept open: {_label(row)}."
        return (confirmation if due is None else f"{confirmation} Reminder set for {_time_label(due, tz)}."), row

    item_id = int(subject) if re.fullmatch(r"[1-9][0-9]{0,17}", subject) else None
    row = conn.execute("SELECT * FROM follow_through_items WHERE chat=? AND user_id=? AND closed=0 "
                       "AND (id=? OR title_key=?)", (*owner, item_id, None if item_id is not None else key)).fetchone()
    if row is None:
        return "I couldn't find that open item. Use the item number from 'What's still open?'", None
    item = row["id"]
    if action in {"close", "resolve"}:
        conn.execute("UPDATE follow_through_items SET closed=1, remind_at=NULL WHERE id=?", (item,))
        return f"Closed {_label(row)}.", None
    if action == "snooze":
        row = conn.execute(
            "UPDATE follow_through_items SET snoozed_until=?, remind_at=CASE WHEN remind_at>0 "
            "THEN max(remind_at, ?) ELSE remind_at END WHERE id=? RETURNING *", (due, due, item),
        ).fetchone()
        return f"Snoozed {_label(row)} until {_time_label(due, tz)}.", row
    row = conn.execute("UPDATE follow_through_items SET remind_at=? WHERE id=? RETURNING *", (due, item)).fetchone()
    return f"Reminder set for {_time_label(due, tz)}: {_label(row)}.", row


async def send_telegram_once(chat_id: str, body: str) -> None:
    from telegram import Bot

    from hearth_nb.channels.telegram import _resolve_telegram_token

    bot = Bot(_resolve_telegram_token())
    try:
        await bot.initialize()
        await bot.send_message(chat_id=int(chat_id), text=body)
    finally:
        with suppress(Exception):
            await bot.shutdown()


class FollowThroughScheduler:
    def __init__(self, data_dir: Path, deliver: Callable[[str, str], Awaitable[None]]) -> None:
        self.data_dir = data_dir
        self.deliver = deliver
        self.cron = CronService(data_dir / "nb" / "follow-through-cron" / "jobs.json", on_job=self.fire)

    async def start(self) -> None:
        await self.cron.start()
        with _store(self.data_dir) as conn:
            rows = conn.execute("SELECT * FROM follow_through_items WHERE remind_at>0").fetchall()
        previous = {job.id for job in self.cron.list_jobs(include_disabled=True)}
        for obsolete in previous - {self.arm(row) for row in rows}:
            self.cron.remove_system_job(obsolete)

    def arm(self, row: sqlite3.Row) -> str | None:
        due = row["remind_at"]
        if not due or due < 0 or not _PRIVATE_CHAT.fullmatch(row["chat"]):
            return None
        return self.cron.register_system_job(CronJob(
            id=f"open-item-{row['id']}-{due}", name="Follow-through reminder", delete_after_run=True,
            schedule=CronSchedule(kind="at", at_ms=max(due, int(time.time() * 1000) + 1000)),
            payload=CronPayload(kind="system_event", message="Follow-through reminder"),
        )).id

    async def fire(self, job: CronJob) -> None:
        if not enabled() or not (match := re.fullmatch(r"open-item-(\d+)-(\d+)", job.id)):
            return
        item, due = map(int, match.groups())
        # A negative due time reserves the send durably across crashes and replays.
        with _store(self.data_dir) as conn:
            row = conn.execute(
                "UPDATE follow_through_items SET remind_at=-remind_at "
                "WHERE id=? AND closed=0 AND remind_at=? AND remind_at BETWEEN 1 AND ? RETURNING *",
                (item, due, int(time.time() * 1000)),
            ).fetchone()
        if row is None or not _PRIVATE_CHAT.fullmatch(row["chat"]):
            return
        from hearth_nb import nudges

        retry_at = None
        try:
            step = nudges.promise_step(row["chat"])  # HEA-497; empty when its flag is off
            await self.deliver(row["chat"], f"Follow-through reminder: {_label(row)}." + step)
            if step:
                nudges.after_follow_through(self.data_dir, row["chat"], row["title"])
        except Exception as exc:
            pre_send_errors = (ConnectionRefusedError, httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
            connection_error = exc.__cause__ if isinstance(exc, NetworkError) else exc
            if isinstance(exc, BadRequest) or isinstance(connection_error, pre_send_errors):
                retry_at = due
            _LOG.warning("Could not confirm follow-through reminder delivery")
        with _store(self.data_dir) as conn:
            conn.execute(
                "UPDATE follow_through_items SET remind_at=max(?, coalesce(snoozed_until, 0)) "
                "WHERE id=? AND remind_at=?", (retry_at, item, -due),
            )


_scheduler: FollowThroughScheduler | None = None


async def start_delivery(settings: HearthSettings, send: Callable[[str, str], Awaitable[None]] | None) -> None:
    global _scheduler
    if not enabled() or _scheduler is not None:
        return
    from hearth_nb.channels.telegram import telegram_chat_allowed

    async def deliver(chat: str, body: str) -> None:
        if not telegram_chat_allowed(int(chat), allowed=settings.telegram_allowed_chat_ids,
                                     unrestricted=settings.telegram_allow_unrestricted):
            raise PermissionError("Follow-through reminder chat is unavailable")
        await (send or send_telegram_once)(chat, body)

    _scheduler = FollowThroughScheduler(settings.data_dir, deliver)
    try:
        await _scheduler.start()
    except Exception:
        stop_delivery()
        _LOG.warning("Could not start follow-through reminders")


def stop_delivery() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.cron.stop()
        _scheduler = None
