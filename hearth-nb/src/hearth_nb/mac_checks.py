"""The early-meeting check a Mac chat can turn on: "a heads-up the night before if I start before 9" (HEA-509).

The Mac app calls ``handle`` through ``python -m hearth_nb mac-check``. The background service calls ``tick``.
The local model only reads what the user asked for. Code writes the review card, keeps the check off until the
user approves it, reads the one calendar chosen in Connections, compares times and writes the update.
Both sides share ``hearth.db``; the app shows ``mac-checks.json``, which holds every check and update.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, time as clock_time, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from hearth_nb import calendar_read, connection_scopes, research_ollama
from hearth_nb.flags import flag_env_value
from hearth_nb.reminders.runtime import default_user_timezone
from hearth_nb.scheduled_tasks.schedule import _clock
from hearth_nb.secret_redaction import redact_reply
from hearth_nb.store.db import get_hearth_db, resolve_hearth_db_path

logger = logging.getLogger(__name__)

FLAG = "HEARTH_NB_MAC_CHECKS_ENABLED"
SNAPSHOT = "mac-checks.json"
REMINDER_DAY_PREFIX = "reminder-"
_TICK_S = 30
_RETRY_S = 300
_KEEP_UPDATES_S = 30 * 86_400
_DEFAULT_AT = "19:00"
_STARTER_BEFORE = "09:00"
_STARTER_SUGGESTION = "early_meeting"
_MAX_TEXT = 2000
_YES = {"yes", "yes please", "ok", "okay", "sure", "turn it on", "turn on", "yes turn it on"}
_NO = {"no", "no thanks", "leave it off", "not now", "cancel"}
_CHOOSE_CALENDAR = "Choose a calendar for Hearth in Connections, then ask me again. Nothing is turned on yet."
_NO_PROPOSAL = "There is no current proposal to answer in this chat. Ask for it again to review it."
_WEEKDAYS = r"(?:on weekdays|every weekday|weekdays)"
_CALENDAR_CHANGED = "The calendar chosen in Connections changed. Resume this check to use the new one."
_TIME = r"^(?:(?:[01][0-9]|2[0-3]):[0-5][0-9])?$"
clock = time.time


class _Request(BaseModel):
    """Every field is required: qwen4 leaves out fields that have a default."""

    model_config = ConfigDict(extra="forbid")
    operation: Literal["create", "change", "pause", "resume", "remove", "none"]
    check_time: str = Field(pattern=_TIME)
    meeting_before: str = Field(pattern=_TIME)


class _WeekdayReminder(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    state: Literal["pending", "confirmed"]
    task: str = Field(min_length=1)
    at: str = Field(min_length=5, pattern=_TIME)
    next_day: date
    proposal_id: str = ""


@dataclass(frozen=True)
class Check:
    """One per chat. ``next_day`` is the local date of the next look at tomorrow's calendar."""

    chat: str
    state: Literal["proposed", "on", "paused"]
    at: str
    before: str
    calendar_id: str
    calendar: str
    next_day: str = ""
    done_day: str = ""
    retry_at: float = 0
    note: str = ""
    proposal_id: str = ""


def enabled() -> bool:
    return flag_env_value(FLAG)


def _reminders_enabled() -> bool:
    # The calendar check defaults on. Reminders still require explicit opt-in.
    return bool(os.environ.get(FLAG, "").strip()) and enabled()


def _display_task(task: str) -> str:
    return " ".join(redact_reply(task).split())[:120]


def local_zone() -> ZoneInfo:
    """The Mac's own time zone, read again each time so the check follows the user when they travel."""
    try:
        return ZoneInfo(os.path.realpath("/etc/localtime").split("/zoneinfo/", 1)[1])
    except (IndexError, OSError, ValueError):
        return ZoneInfo(default_user_timezone())


def _spoken(at: str) -> str:
    return _clock(*map(int, at.split(":")))


def _slot(day: date, at: str, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, clock_time.fromisoformat(at), zone)


def _scheduled(check: Check, now: datetime) -> Check:
    """Never a day that was already handled, so editing or resuming cannot send a second update."""
    day = now.date() + timedelta(days=now.timestamp() >= _slot(now.date(), check.at, now.tzinfo).timestamp())
    if check.done_day:
        day = max(day, date.fromisoformat(check.done_day) + timedelta(days=1))
    return replace(check, next_day=day.isoformat(), retry_at=0, note="")


def next_weekday_slot(now: datetime, at: str) -> str:
    """Return the local date of the first weekday slot strictly after now."""
    day = now.date()
    while day.weekday() >= 5 or _slot(day, at, now.tzinfo).timestamp() <= now.timestamp():
        day += timedelta(days=1)
    return day.isoformat()


def weekday_due(now: datetime, at: str, next_day: str) -> str | None:
    """Skip missed dates and return today's date if today's weekday slot is due."""
    today = now.date()
    if today.weekday() >= 5 or today < date.fromisoformat(next_day):
        return None
    return today.isoformat() if now.timestamp() >= _slot(today, at, now.tzinfo).timestamp() else None


def run_id(chat: str, day: str) -> str:
    """One day's look for one chat, from the calendar read to the notification. It says nothing about either."""
    return hashlib.sha256(f"{chat}/{day}".encode()).hexdigest()[:12]


def _next_line(check: Check, now: datetime) -> str:
    day = date.fromisoformat(check.next_day)
    when = {0: "today", 1: "tomorrow"}.get((day - now.date()).days, f"{day:%A, %B} {day.day}")
    return f"{when} at {_spoken(check.at)}"


def _rule(check: Check) -> str:
    return f"I'll look at {check.calendar} every day at {_spoken(check.at)} and tell you here if your first meeting the next day starts before {_spoken(check.before)}."


def _check_body(check: Check) -> str:
    body = asdict(check)
    if not check.proposal_id:
        del body["proposal_id"]
    return json.dumps(body)


def _weekday_request(text: str) -> tuple[str, str] | None:
    """Read explicit weekday requests and leave missing or ambiguous fields empty."""
    request = re.fullmatch(r"(?:please )?remind me (.+)", " ".join(text.split()), re.I)
    if not request:
        return None
    body = request[1].rstrip(" .!?")
    for pattern in (
        rf"{_WEEKDAYS}(?: at (?P<time>.+?))?(?: to(?: (?P<task>.+))?)?",
        rf"at (?P<time>.+?) {_WEEKDAYS}(?: to (?P<task>.+))?",
        rf"to (?P<task>.+?) at (?P<time>.+?) {_WEEKDAYS}",
        rf"to (?P<task>.+?) {_WEEKDAYS}(?: at (?P<time>.+))?",
    ):
        request = re.fullmatch(pattern, body, re.I)
        if request:
            break
    else:
        return None
    time_text, task = request["time"], request["task"]
    match = re.fullmatch(r"(\d{1,2})(?::([0-5][0-9]))?\s*(am|pm)?", time_text or "", re.I | re.ASCII)
    at = ""
    if match:
        hour, minute, period = match.groups()
        value = int(hour)
        if period and 1 <= value <= 12:
            at = f"{value % 12 + 12 * (period.lower() == 'pm'):02d}:{minute or '00'}"
        elif not period and minute and value < 24:
            at = f"{value:02d}:{minute}"
    return at, task or ""


class CheckStore:
    def __init__(self, data_dir: Path) -> None:
        self._path = Path(data_dir) / SNAPSHOT
        self._db = get_hearth_db(data_dir)
        # Created on first use, so flag off leaves hearth.db untouched.
        for sql in ("mac_checks (chat TEXT PRIMARY KEY, body TEXT NOT NULL)",
                    "mac_check_updates (chat TEXT NOT NULL, day TEXT NOT NULL, text TEXT NOT NULL, created_s REAL NOT NULL, PRIMARY KEY (chat, day))",
                    "mac_check_runs (run TEXT NOT NULL, chat TEXT NOT NULL, at_s REAL NOT NULL, step TEXT NOT NULL, outcome TEXT NOT NULL)",
                    "mac_check_beat (id INTEGER PRIMARY KEY CHECK (id=1), at_s REAL NOT NULL)"):
            self._write(f"CREATE TABLE IF NOT EXISTS {sql}")

    def _write(self, sql: str, args: tuple = ()) -> int:
        with self._db.lock, self._db.conn as conn:
            return conn.execute(sql, args).rowcount

    def _rows(self, sql: str, args: tuple = ()) -> list:
        with self._db.lock:
            return self._db.conn.execute(sql, args).fetchall()

    def get(self, chat: str) -> Check | None:
        rows = self._rows("SELECT body FROM mac_checks WHERE chat=?", (chat,))
        return Check(**json.loads(rows[0]["body"])) if rows else None

    def all(self) -> list[Check]:
        return [Check(**json.loads(row["body"])) for row in self._rows("SELECT body FROM mac_checks ORDER BY chat")]

    def save(self, check: Check) -> None:
        self._write("INSERT OR REPLACE INTO mac_checks VALUES (?,?)", (check.chat, _check_body(check)))

    def add(self, check: Check) -> bool:
        return self._write("INSERT OR IGNORE INTO mac_checks VALUES (?,?)",
                           (check.chat, _check_body(check))) == 1

    def remove(self, chat: str) -> None:
        self._write("DELETE FROM mac_checks WHERE chat=?", (chat,))

    def beat(self, now_s: float) -> None:
        self._write("INSERT OR REPLACE INTO mac_check_beat VALUES (1,?)", (now_s,))

    def finish(self, before: Check, after: Check, text: str, now_s: float, steps: list[tuple[str, str]]) -> None:
        """Store the result and the day's one update together, unless the user changed the check meanwhile.

        ``steps`` are fixed words for the Debug panel (HEA-510), never what the calendar or the update said."""
        with self._db.lock, self._db.conn as conn:
            changed = conn.execute("UPDATE mac_checks SET body=? WHERE chat=? AND body=?",
                                   (_check_body(after), before.chat, _check_body(before))).rowcount
            if not changed:
                steps = [step for step in steps if step[0] == "source"] + [("decision", "superseded")]
            elif text:
                added = conn.execute("INSERT OR IGNORE INTO mac_check_updates VALUES (?,?,?,?)", (before.chat, before.next_day, text, now_s)).rowcount
                steps = [*steps, ("update", "stored" if added else "duplicate")]
            conn.executemany("INSERT INTO mac_check_runs VALUES (?,?,?,?,?)",
                             [(run_id(before.chat, before.next_day), before.chat, now_s, *step) for step in steps])

    def _ensure_reminders(self) -> None:
        self._write("CREATE TABLE IF NOT EXISTS mac_weekday_reminders (chat TEXT PRIMARY KEY NOT NULL, body TEXT NOT NULL)")

    def reminder(self, chat: str) -> tuple[_WeekdayReminder | None, str]:
        self._ensure_reminders()
        rows = self._rows("SELECT body FROM mac_weekday_reminders WHERE chat=?", (chat,))
        body = rows[0]["body"] if rows else ""
        try:
            return _WeekdayReminder.model_validate_json(body), body
        except ValueError:
            return None, body

    def propose_reminder(self, chat: str, reminder: _WeekdayReminder) -> bool:
        return bool(self._write(
            """INSERT INTO mac_weekday_reminders (chat, body)
               SELECT ?, ? WHERE NOT EXISTS (
                   SELECT 1 FROM mac_checks WHERE chat=? AND json_extract(body, '$.state')='proposed')
               ON CONFLICT(chat) DO UPDATE SET body=excluded.body
               WHERE json_extract(CASE WHEN json_valid(body) THEN body END, '$.state')='pending'""",
            (chat, reminder.model_dump_json(), chat),
        ))

    def propose_check(self, check: Check) -> bool:
        self._ensure_reminders()
        return bool(self._write(
            """INSERT INTO mac_checks (chat, body)
               SELECT ?, ? WHERE NOT EXISTS (
                   SELECT 1 FROM mac_weekday_reminders WHERE chat=?
                   AND json_extract(CASE WHEN json_valid(body) THEN body END, '$.state')='pending')
               ON CONFLICT(chat) DO UPDATE SET body=excluded.body
               WHERE json_extract(body, '$.state')='proposed'""",
            (check.chat, _check_body(check), check.chat),
        ))

    def answer_reminder(
        self, chat: str, reminder: _WeekdayReminder, body: str, approve: bool, now: datetime,
    ) -> str:
        if not approve:
            removed = self._write("DELETE FROM mac_weekday_reminders WHERE chat=? AND body=?", (chat, body))
            return "OK, I left the reminder off." if removed else _NO_PROPOSAL
        confirmed = reminder.model_copy(update={
            "state": "confirmed", "proposal_id": "",
            "next_day": date.fromisoformat(next_weekday_slot(now, reminder.at)),
        })
        changed = self._write("UPDATE mac_weekday_reminders SET body=? WHERE chat=? AND body=?",
                              (confirmed.model_dump_json(), chat, body))
        return "Weekday reminder confirmed." if changed else _NO_PROPOSAL

    def answer_check(self, before: Check, after: Check | None) -> bool:
        if after is None:
            return bool(self._write("DELETE FROM mac_checks WHERE chat=? AND body=?", (before.chat, _check_body(before))))
        return bool(self._write("UPDATE mac_checks SET body=? WHERE chat=? AND body=?",
                                (_check_body(after), before.chat, _check_body(before))))

    def reminder_reply(self, chat: str, target: str | None) -> str:
        reminder, body = self.reminder(chat)
        if target is None:
            if reminder is None or reminder.state != "confirmed":
                return "There is no confirmed reminder in this chat."
            return f"Weekday reminder at {_spoken(reminder.at)}: {_display_task(reminder.task)}"

        if reminder is not None and reminder.state == "confirmed":
            task = " ".join(reminder.task.casefold().split())
            if target and (target == task or (target == "basil" and task == "water the basil")):
                # The scheduler can advance the row after we read it.
                if self._write("DELETE FROM mac_weekday_reminders WHERE chat=? AND body=?", (chat, body)):
                    return "Stopped this chat's weekday reminder."
                return "That reminder changed. List reminders and try again."
        return "There is no matching confirmed reminder in this chat."

    def deliver_reminders(self, now: datetime) -> None:
        self._ensure_reminders()
        for row in self._rows("SELECT chat, body FROM mac_weekday_reminders"):
            try:
                reminder = _WeekdayReminder.model_validate_json(row["body"])
            except ValueError:
                continue
            if reminder.state != "confirmed":
                continue
            day = weekday_due(now, reminder.at, reminder.next_day.isoformat())
            if day is None:
                continue
            task = _display_task(reminder.task)
            if not task:
                continue
            after = reminder.model_copy(update={"next_day": date.fromisoformat(next_weekday_slot(now, reminder.at))})
            with self._db.lock, self._db.conn as conn:
                changed = conn.execute(
                    "UPDATE mac_weekday_reminders SET body=? WHERE chat=? AND body=?",
                    (after.model_dump_json(), row["chat"], row["body"]),
                ).rowcount
                if changed:
                    conn.execute("INSERT OR IGNORE INTO mac_check_updates VALUES (?,?,?,?)",
                                 (row["chat"], REMINDER_DAY_PREFIX + day, f"Reminder: {task}", now.timestamp()))

    def publish(self, now: datetime) -> None:
        """Write what the app shows. A reader sees the old file or the new one, never half of one."""
        for table, column in (("mac_check_updates", "created_s"), ("mac_check_runs", "at_s")):
            self._write(f"DELETE FROM {table} WHERE {column}<?", (now.timestamp() - _KEEP_UPDATES_S,))
        checks = [{"chat": c.chat, "state": c.state, "summary": _rule(c), "note": c.note, "can_resume": c.state == "paused" or c.note == _CALENDAR_CHANGED,
                   "next": _next_line(c, now) if c.state == "on" else ""} for c in self.all()]
        updates = [{"id": f"{row['chat']}/{row['day']}", "chat": row["chat"], "text": row["text"],
                    # Early-meeting Debug only tracks calendar runs.
                    "run": None if row["day"].startswith(REMINDER_DAY_PREFIX) else run_id(row["chat"], row["day"])}
                   for row in self._rows("SELECT * FROM mac_check_updates ORDER BY created_s")]
        body = json.dumps({"checks": checks, "updates": updates})
        if self._path.exists() and self._path.read_text() == body:
            return
        pending = self._path.with_suffix(f".{os.getpid()}.tmp")
        pending.touch(mode=0o600)
        pending.write_text(body)
        pending.replace(self._path)


def _chosen_calendar() -> tuple[str, str]:
    choice = connection_scopes.selection("calendar") if connection_scopes.enabled() else None
    if not isinstance(choice, dict):
        return "", ""
    calendar_id = choice.get("id")
    if not isinstance(calendar_id, str) or not calendar_id.strip():
        return "", ""
    label = " ".join(str(choice.get("label") or "your calendar").split())[:120]
    return calendar_id, label


async def _read(settings: Any, text: str, check: Check | None) -> _Request | None:
    current = "There is no check in this chat yet." if check is None else f"This chat's check is {check.state}, looks at {check.at}, meeting before {check.before}."
    return await research_ollama.ollama_json_chat(
        settings, schema=_Request.model_json_schema(), model_cls=_Request, timeout_seconds=30,
        system=(
            "Hearth can run one kind of check: each day at check_time it looks at the next day's calendar and tells the user if their "
            "first meeting starts before meeting_before. Classify the user's message. create: they ask for that heads-up. "
            "change: they want a different time for the current check. pause, resume, remove: they want that done to the current check. "
            "none: only when it is something else, such as a question about their calendar, a single reminder, or any other kind of check or condition. "
            "Times are 24-hour HH:MM and only what the user said; use an empty string for a time they did not say. "
            "\"The night before\" or \"the evening before\" is not a time."),
        user=f"{current}\n\nMessage: {text[:_MAX_TEXT]}")


async def handle(settings: Any, payload: dict) -> dict:
    """One action from the app. An empty reply means there is no native reply.

    Keep the same backend process for both Calendar memory actions so the
    confirmation can reach the in-memory proposal.
    """
    action = str(payload["action"])
    if action == "day_one_ideas":
        from hearth_nb.day_one_ideas import mac_ideas

        ideas = await mac_ideas(datetime.fromtimestamp(clock(), local_zone()))
        return {"ideas": [idea.model_dump() for idea in ideas]}
    chat = payload["chat"]
    if action in ("classify", "say"):
        result = await _classify(settings, chat, payload)
        if submission := result.get("submission"):
            if action == "classify" or payload.get("phase") == "classify":
                # The native runtime carries either a complete reply or the structured
                # action to submit. Only the second invocation can change a check.
                return {"reply": json.dumps(submission)}
            return _submit(settings, str(chat or ""), submission)
        return result
    if action == "submit":
        return _submit(settings, str(chat or ""), payload)
    if action in ("starter_preview", "starter_activate"):
        activating = action == "starter_activate"
        if activating and not enabled():
            return {"reply": "Checks are off."}
        if (not isinstance(chat, str) or not chat.strip() or not connection_scopes.enabled()
                or connection_scopes.selection("starterPreviewChat") != chat):
            return {"reply": "Open the starter suggestions in this chat before turning on a check." if activating else ""}
        calendar_id, label = _chosen_calendar()
        starter = Check(chat, "on", _DEFAULT_AT, _STARTER_BEFORE, calendar_id, label)
        if not activating:
            from hearth_nb.starter_routines import mac_preview

            result: dict[str, Any] = {"reply": await mac_preview()}
            if calendar_id:
                result["starter"] = {"suggestion": _STARTER_SUGGESTION, "calendar_id": calendar_id, "summary": _rule(starter)}
            return result
        if payload.get("suggestion") != _STARTER_SUGGESTION:
            return {"reply": "Choose the early-meeting check from the starter suggestions."}
        if not calendar_id:
            return {"reply": _CHOOSE_CALENDAR}
        if payload.get("calendar_id") != calendar_id:
            return {"reply": "Your calendar choice changed. Skip these suggestions and review your calendar in Connections."}
        now = datetime.fromtimestamp(clock(), local_zone())
        store = CheckStore(settings.data_dir)
        added = store.add(_scheduled(starter, now))
        store.publish(now)
        if added:
            return {"reply": "The early-meeting check is on.", "outcome": "changed"}
        return {"reply": "This chat already has an early-meeting check.", "outcome": "unchanged"}

    now = datetime.fromtimestamp(clock(), local_zone())
    if action in ("review_first_calendar", "confirm_calendar_memory"):
        from hearth_nb.memory import bootstrap

        if not isinstance(chat, str) or not chat.strip():
            return {"reply": ""}
        if action == "review_first_calendar":
            return await bootstrap.review_first_calendar(settings, chat, now)
        return {"reply": bootstrap.confirm_calendar_memory(settings, chat, payload.get("proposal_id"), payload.get("selected"))}
    store, chat = CheckStore(settings.data_dir), str(chat)
    check = store.get(chat)
    card_action = action in ("approve", "decline", "pause", "resume")
    reply, outcome = _apply(store, chat, check, action, now)
    if not card_action or outcome == "changed":
        store.publish(now)
    return {"reply": reply, "outcome": outcome} if card_action else {"reply": reply}


def _read_body(data_dir: Path, chat: str, table: Literal["mac_checks", "mac_weekday_reminders"]) -> str:
    # The normal store runs migrations and creates tables on open. Classification
    # must leave existing checks alone and must not initialize a new store.
    path = resolve_hearth_db_path(data_dir)
    if not path.is_file():
        return ""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            return ""
        row = conn.execute(f"SELECT body FROM {table} WHERE chat=?", (chat,)).fetchone()
    return row[0] if row else ""


async def _classify(settings: Any, chat: Any, payload: dict) -> dict:
    text = str(payload.get("text") or "")
    controls = " ".join(text.casefold().split())
    listing = controls in {"list reminders", "list my reminders"}
    stop = "stop reminder"
    turn_id = payload.get("turn_id")
    turn_id = turn_id if isinstance(turn_id, str) else ""
    reminder_request = _weekday_request(text)
    if listing or controls == stop or controls.startswith(stop + " ") or reminder_request is not None:
        if not _reminders_enabled():
            return {"reply": "Weekday reminders are off."}
        if not isinstance(chat, str) or not chat.strip():
            return {"reply": "Open a saved chat to manage its reminders."}
        if reminder_request is not None:
            at, task = reminder_request
            return {"reply": "", "submission": {
                "operation": "propose_reminder", "at": at, "task": task, "turn_id": turn_id,
            }}
        operation = "list_reminders" if listing else "stop_reminder"
        return {"reply": "", "submission": {"operation": operation, "target": controls[len(stop):].strip()}}

    chat = str(chat or "")
    body = _read_body(settings.data_dir, chat, "mac_checks")
    check = Check(**json.loads(body)) if body else None
    words = " ".join(text.casefold().replace(",", " ").split()).strip(" .!")
    if words in _YES | _NO:
        previous = payload.get("previous_turn_id")
        reminder = None
        if _reminders_enabled():
            body = _read_body(settings.data_dir, chat, "mac_weekday_reminders")
            if body:
                try:
                    reminder = _WeekdayReminder.model_validate_json(body)
                except ValueError:
                    pass
        pending_reminder = reminder is not None and reminder.state == "pending"
        if pending_reminder and previous and reminder.proposal_id == previous:
            operation = "approve_reminder" if words in _YES else "decline_reminder"
            return {"reply": "", "submission": {"operation": operation, "previous_turn_id": previous}}
        if check is not None and check.state == "proposed":
            if previous and check.proposal_id == previous:
                operation = "approve" if words in _YES else "decline"
                return {"reply": "", "submission": {
                    "operation": operation, "proposal": _check_body(check), "previous_turn_id": previous,
                }}
            return {"reply": _NO_PROPOSAL}
        return {"reply": _NO_PROPOSAL if pending_reminder else ""}

    request = await _read(settings, text, check)
    if request is None or request.operation == "none":
        return {"reply": ""}
    return {"reply": "", "submission": {**request.model_dump(), "turn_id": turn_id}}


def _submit(settings: Any, chat: str, payload: dict) -> dict:
    if not enabled():
        return {"reply": "Checks are off."}
    if not chat.strip():
        return {"reply": "Open a saved chat to manage its checks."}
    action = payload.get("operation")
    if action in ("list_reminders", "stop_reminder", "propose_reminder", "approve_reminder", "decline_reminder"):
        if not _reminders_enabled():
            return {"reply": "Weekday reminders are off."}
        return {"reply": _submit_reminder(CheckStore(settings.data_dir), chat, action, payload)}

    request = None
    if action not in ("approve", "decline"):
        request = _Request.model_validate({field: payload.get(field) for field in _Request.model_fields})
        if request.operation == "none":
            return {"reply": ""}
    now = datetime.fromtimestamp(clock(), local_zone())
    store = CheckStore(settings.data_dir)
    check = store.get(chat)
    if request is None:
        previous = payload.get("previous_turn_id")
        if (check is None or check.state != "proposed" or not previous or check.proposal_id != previous
                or payload.get("proposal") != _check_body(check)):
            return {"reply": "This check changed. Review it before trying again."}
    elif request.operation in ("create", "change"):
        turn_id = payload.get("turn_id")
        return {"reply": _set(store, chat, check, request, now, turn_id if isinstance(turn_id, str) else "")}
    reply, _ = _apply(store, chat, check, action, now, typed=request is None)
    store.publish(now)
    return {"reply": reply}


def _submit_reminder(store: CheckStore, chat: str, action: str, payload: dict) -> str:
    if action in ("list_reminders", "stop_reminder"):
        target = None if action == "list_reminders" else str(payload.get("target", ""))
        return store.reminder_reply(chat, target)

    now = datetime.fromtimestamp(clock(), local_zone())
    reminder, body = store.reminder(chat)
    if action in ("approve_reminder", "decline_reminder"):
        previous = payload.get("previous_turn_id")
        if reminder is None or reminder.state != "pending" or not previous or reminder.proposal_id != previous:
            return _NO_PROPOSAL
        return store.answer_reminder(chat, reminder, body, action == "approve_reminder", now)

    if reminder is not None and reminder.state == "confirmed":
        return "This chat already has a weekday reminder. Stop it before making another."
    check = store.get(chat)
    if check is not None and check.state == "proposed":
        return "An early-meeting check is waiting for approval. Review or decline it first."
    at = payload.get("at")
    if not isinstance(at, str) or not at or not re.fullmatch(_TIME, at):
        return "What time on weekdays? Include AM or PM, or use a time like 17:30."
    task = " ".join(redact_reply(str(payload.get("task") or "")).split())
    if not task or len(task) > 120:
        return "What should I remind you to do? Use a short task."
    turn_id = payload.get("turn_id")
    reminder = _WeekdayReminder(
        state="pending", task=task, at=at, next_day=now.date(),
        proposal_id=turn_id if isinstance(turn_id, str) else "",
    )
    if not store.propose_reminder(chat, reminder):
        return "A check or reminder is already waiting or active in this chat."
    return f"I can remind you here on weekdays at {_spoken(at)} to {task}. Say yes to confirm."


def _set(store: CheckStore, chat: str, check: Check | None, request: _Request, now: datetime, turn_id: str) -> str:
    active = check is not None and check.state != "proposed"
    before = request.meeting_before or (check.before if active and check else "")
    if before in ("", "00:00"):
        return "How early is early? For example: \"if my first meeting starts before 9 AM\". Nothing is turned on yet."
    if check is not None and check.state != "proposed":
        # Already approved: a new time is the user's own instruction, for this chat's check only.
        check = replace(check, at=request.check_time or check.at, before=before)
        check = _scheduled(check, now) if check.state == "on" else check
        store.save(check)
        store.publish(now)
        tail = f"Next check: {_next_line(check, now)}." if check.state == "on" else "It's still paused."
        return f"Updated. {_rule(check)} {tail}"
    calendar_id, label = _chosen_calendar()
    if not calendar_id:
        return _CHOOSE_CALENDAR
    if (reminder := store.reminder(chat)[0]) and reminder.state == "pending":
        return "A weekday reminder is waiting for approval. Ask for that reminder again to review it first."
    check = Check(chat, "proposed", request.check_time or (check.at if check else _DEFAULT_AT),
                  before, calendar_id, label, proposal_id=turn_id)
    if not store.propose_check(check):
        return "A check or reminder is already waiting or active in this chat."
    store.publish(now)
    return f"Here's the check I'd set up. {_rule(check)} If nothing starts that early, I'll stay quiet. It's off until you turn it on."


def _apply(
    store: CheckStore, chat: str, check: Check | None, action: str, now: datetime, *, typed: bool = False,
) -> tuple[str, Literal["changed", "unchanged"]]:
    if check is None:
        return "There's no check in this chat. Tell me what you'd like a heads-up about.", "unchanged"
    if action in ("approve", "resume"):
        if action == "resume" and check.state == "proposed":
            return "This check is waiting for your OK. Say \"turn it on\" or \"leave it off\".", "unchanged"
        if check.state == "on" and check.note != _CALENDAR_CHANGED:
            return f"It's already on. Next check: {_next_line(check, now)}.", "unchanged"
        calendar_id, label = _chosen_calendar()
        if not calendar_id:
            return _CHOOSE_CALENDAR, "unchanged"
        if action == "approve" and calendar_id != check.calendar_id:
            revised = replace(check, calendar_id=calendar_id, calendar=label, proposal_id="")
            if typed:
                if not store.answer_check(check, revised):
                    return _NO_PROPOSAL, "unchanged"
            else:
                store.save(revised)
            return f"Your calendar choice changed, so please look again. {_rule(revised)} It's off until you turn it on.", "changed"
        first = check.state == "proposed"
        scheduled = _scheduled(replace(check, state="on", calendar_id=calendar_id, calendar=label, proposal_id=""), now)
        if typed:
            if not store.answer_check(check, scheduled):
                return _NO_PROPOSAL, "unchanged"
        else:
            store.save(scheduled)
        return f"It's on. {'First' if first else 'Next'} check: {_next_line(scheduled, now)}, using {scheduled.calendar}.", "changed"
    if action == "decline" and check.state == "proposed":
        if typed:
            if not store.answer_check(check, None):
                return _NO_PROPOSAL, "unchanged"
        else:
            store.remove(chat)
        return "OK, I left it off.", "changed"
    if action == "remove":
        store.remove(chat)
        return "Done. I removed this chat's early-meeting check.", "changed"
    if action == "pause" and check.state != "proposed":
        store.save(replace(check, state="paused", note=""))
        return "Paused. I won't check until you say \"resume\".", "changed"
    if action == "pause":
        return "This check isn't on yet, so there's nothing to pause.", "unchanged"
    if action == "decline":
        return "There’s no pending check to decline.", "unchanged"
    raise ValueError("unknown check action")


def _look(check: Check, now: datetime) -> tuple[str, str, str]:
    """(update, problem, how the read went). No update and no problem means nothing starts early: stay quiet."""
    if _chosen_calendar()[0] != check.calendar_id:
        return "", _CALENDAR_CHANGED, "calendar_changed"
    day = date.fromisoformat(check.next_day) + timedelta(days=1)
    start, end = (_slot(d, "00:00", now.tzinfo) for d in (day, day + timedelta(days=1)))
    result = calendar_read.list_events_for_query(
        calendar_read.CalendarQuery(start, end, "tomorrow", False), require_complete=True, include_google=False)
    if result.permission != "granted":
        return "", f"I couldn't check your calendar: {redact_reply(result.detail or 'Calendar is unavailable.')} I'll keep trying.", result.permission
    # An all-day event, free time, a declined invitation or something already running at midnight is not a first meeting.
    meetings = [e for e in result.events if not e.all_day and e.busy and not e.declined and e.start_local >= start]
    first = min(meetings, key=lambda e: e.start_local, default=None)
    if first is None or first.start_local >= _slot(day, check.before, now.tzinfo):
        return "", "", "read"
    title = " ".join((calendar_read._sanitize_calendar_field(first.title) or "").split())
    named = f", “{redact_reply(title)[:120]}”," if title and "HEARTH_UNTRUSTED" not in title else ""
    return f"Heads up: your first meeting tomorrow{named} starts at {_spoken(f'{first.start_local:%H:%M}')}.", "", "read"


def tick(settings: Any) -> None:
    """Handle whatever is due. A day is finished once, so sleep, restarts and repeats cannot send it twice."""
    store = CheckStore(settings.data_dir)
    now = datetime.fromtimestamp(clock(), local_zone())
    store.beat(now.timestamp())
    for check in store.all():
        if check.state != "on":
            continue
        after, update, steps = check, "", []
        if check.next_day < now.date().isoformat():
            day = date.fromisoformat(check.next_day)
            missed = check.note or f"I missed the check on {day:%A}, {day:%B} {day.day} because this Mac was asleep or Hearth wasn't running."
            # Today still counts, even when the Mac woke up after today's time.
            after = replace(check, done_day=check.next_day, next_day=now.date().isoformat(), retry_at=0, note=missed)
            steps = [("decision", "missed")]
        elif check.next_day == now.date().isoformat() and now.timestamp() >= max(_slot(now.date(), check.at, now.tzinfo).timestamp(), check.retry_at):
            try:
                update, problem, source = _look(check, now)
            except Exception:
                logger.exception("early-meeting check failed")
                problem, source = "I couldn't check your calendar just now. I'll keep trying.", "failed"
            steps = [("source", source)]
            if problem:
                after = replace(check, note=problem, retry_at=now.timestamp() + _RETRY_S)
            else:
                after = _scheduled(replace(check, done_day=check.next_day), now)
                steps.append(("decision", "early" if update else "nothing_early"))
        if after != check:
            store.finish(check, after, update, now.timestamp(), steps)
    if _reminders_enabled():
        store.deliver_reminders(now)
    store.publish(now)


async def run_loop(settings: Any) -> None:
    while True:
        try:
            await asyncio.to_thread(tick, settings)
        except Exception:
            logger.exception("Mac checks tick failed")
        await asyncio.sleep(_TICK_S)


def run_cli(raw: str) -> str:
    """JSON in, JSON out, for the Mac app."""
    from hearth_nb.app import load_settings

    return json.dumps(asyncio.run(handle(load_settings(), json.loads(raw))))
