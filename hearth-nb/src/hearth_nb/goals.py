"""Deterministic goal turns and consented check-ins backed by hearth.db."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable

from nanobot.cron.service import CronService
from nanobot.cron.types import CronJob, CronPayload, CronSchedule

from hearth_nb.reply_sanitize import sanitize_assistant_reply
from hearth_nb.store.db import HearthDbHandle, get_hearth_db

_CREATE = re.compile(
    r"(?:create (?:a )?goal: *(?P<explicit>.+)|i (?:want|would like) to (?P<target>.+)"
    r"|help me (?P<followup>.+?), *check[ -]in on me)[.!]?", re.I
)
_MONTH = (r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
          r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?")
_WEEKDAY = r"mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?"
_DEADLINE = re.compile(
    rf"(?:today|tomorrow|(?:this |next )?(?:{_WEEKDAY})|(?:this|next) (?:week|month|year)"
    rf"|(?:the )?end of (?:the |this |next )?(?:day|week|month|quarter|year|{_MONTH})"
    rf"|(?:{_MONTH})\.?(?: \d{{1,2}}(?:st|nd|rd|th)?(?:,? \d{{4}})?| \d{{4}})?"
    rf"|\d{{1,2}}(?:st|nd|rd|th)? (?:{_MONTH})\.?(?: \d{{4}})?"
    r"|\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/.]\d{1,2}(?:[-/.]\d{2,4})?)",
    re.I,
)
_LIST = re.compile(r"(?:what are my goals|list (?:my )?goals)[?.!]?", re.I)
_EDIT = re.compile(
    r"(update|rename|schedule|stop|remove) (?:goal ([1-9][0-9]{0,8})|my goal)(?:: *(.+))?",
    re.I,
)
_QUOTED = re.compile(r"Goal ([1-9][0-9]{0,8}) check-in \(([^\n]+)\)")
_STOP = {
    "stop checking in", "stop checking in on me", "stop check-ins", "stop checkins",
    "stop my goal", "stop", "stop it", "no more", "no more check-ins",
}
_DATE = re.compile(
    r"(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d))( weekly)?",
    re.I,
)
_CATCH_UP = 24 * 60 * 60
_WEEK = 7 * _CATCH_UP
_LIST_LIMIT = 7
_FAILED = "Check-in failed. Retry pending"
_TIME_FORMAT = "YYYY-MM-DD HH:MM with a UTC offset (or Z), optionally followed by 'weekly'"
_LOG = logging.getLogger(__name__)


class GoalDeliveryUnconfirmed(Exception):
    """The provider might have accepted a check-in without acknowledging it."""


def _utc_label(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


@contextmanager
def _transaction(db: HearthDbHandle):
    with db.lock, db.conn as conn:
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def _open(data_dir: Path) -> HearthDbHandle:
    # Initialize only on opt-in, leaving the default database schema unchanged.
    db = get_hearth_db(data_dir)
    with _transaction(db) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS goals (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL,
                title TEXT NOT NULL, step TEXT NOT NULL, due INTEGER,
                weekly INTEGER NOT NULL DEFAULT 0, last_due INTEGER,
                checkin_issue TEXT, sending INTEGER NOT NULL DEFAULT 0,
                UNIQUE(chat_id, title)
            )""")
        columns = {column["name"] for column in conn.execute("PRAGMA table_info(goals)")}
        if "checkin_issue" not in columns:
            conn.execute("ALTER TABLE goals ADD COLUMN checkin_issue TEXT")
        if "sending" not in columns:
            conn.execute("ALTER TABLE goals ADD COLUMN sending INTEGER NOT NULL DEFAULT 0")
        conn.execute("""CREATE TABLE IF NOT EXISTS goal_turns (
                chat_id TEXT NOT NULL, message_id TEXT NOT NULL,
                PRIMARY KEY(chat_id, message_id)
            )""")
    return db


def _goal_line(row: sqlite3.Row) -> str:
    due = row["due"]
    schedule = f"Next check-in {_utc_label(due)}" if due is not None else "No check-in scheduled"
    if row["weekly"] and due is not None:
        schedule += " (weekly)"
    if row["sending"]:
        schedule += ". Check-in delivery is unconfirmed"
    elif row["checkin_issue"]:
        schedule += f'. {row["checkin_issue"]}'
    return f'Goal {row["id"]} • {row["title"]}\nNext step — {row["step"]}\n{schedule}.'


def goal_reply(
    data_dir: Path, chat_id: str, text: str, message_id: str | None,
    reply_target: str | None = None, *, can_schedule: bool, now: Callable[[], float] = time.time,
) -> str | None:
    text = text.strip()
    command = text.rstrip(".?!").casefold()
    quoted = _QUOTED.fullmatch(reply_target.split("\n", 1)[0]) if reply_target else None
    edit = _EDIT.fullmatch(text) or _EDIT.fullmatch(text.rstrip(".?!"))
    stop = command in _STOP
    title = None
    if create := _CREATE.fullmatch(text):
        title = create["explicit"] or create["followup"]
        if title is None:
            target = create["target"].rstrip(".!?")
            task, _, deadline = target.lower().rpartition(" by ")
            if task.strip() and _DEADLINE.fullmatch(deadline.strip()):
                title = target
    listing = _LIST.fullmatch(text)
    if not (title or listing or edit or quoted or stop):
        return None
    if not listing and not message_id:
        return "I couldn't identify that goal request. Please send it again from Telegram."

    try:
        with _transaction(_open(data_dir)) as conn:
            if listing:
                rows = conn.execute(
                    "SELECT * FROM goals WHERE chat_id=? ORDER BY id LIMIT ?",
                    (chat_id, _LIST_LIMIT + 1),
                ).fetchall()
                if not rows:
                    return "You have no saved goals."
                lines = []
                units = 0
                for row in rows:
                    line = _goal_line(row)
                    units += len(line.encode("utf-16-le")) // 2 + 2
                    if len(lines) == _LIST_LIMIT or units > 4000:
                        lines.append("More goals are saved.")
                        break
                    lines.append(line)
                return "\n\n".join(lines)
            if not conn.execute(
                "INSERT OR IGNORE INTO goal_turns VALUES (?, ?)", (chat_id, message_id)
            ).rowcount:
                return "I already processed that goal request."
            if stop:
                if quoted:
                    return _edit_goal(conn, chat_id, "stop", quoted[1], None, now())
                conn.execute(
                    "UPDATE goals SET due=NULL, weekly=0, last_due=NULL, sending=0, "
                    "checkin_issue=NULL WHERE chat_id=?", (chat_id,),
                )
                return "Stopped check-ins for all goals in this chat."
            if title:
                title = title.strip().rstrip(".!")
                if not 1 <= len(title) <= 240 or not title.isprintable():
                    return "Please give the goal in 1 to 240 characters."
                step = "Choose one milestone for this week and block out time for the first task."
                if re.match(r"run (?:a |the )?\d", title, re.I):
                    step = "Note how far you can run comfortably and choose a short first run this week."
                elif re.match(r"(?:write|draft|finish writing)\b", title, re.I):
                    step = "Sketch an outline and block out time to draft the first section."
                row = conn.execute(
                    "INSERT INTO goals(chat_id, title, step) VALUES (?, ?, ?) "
                    "ON CONFLICT(chat_id, title) DO UPDATE SET title=excluded.title RETURNING *",
                    (chat_id, title, step),
                ).fetchone()
                return (f"{_goal_line(row)}\n"
                        f"To agree on a check-in, send Schedule goal {row['id']}: {_TIME_FORMAT}.")
            if edit:
                action, goal_id, value = edit.groups()
                if action.lower() == "schedule" and not can_schedule:
                    return "Set goal check-ins from the Telegram chat where you want to receive them."
                return _edit_goal(conn, chat_id, action.lower(), goal_id, value, now())
            return _edit_goal(conn, chat_id, "update", quoted[1], text, now(), quoted[2])
    except (sqlite3.Error, OSError):
        _LOG.warning("Could not access the goal store")
        return "I couldn't complete that goal request. Please try again."


def _edit_goal(conn: sqlite3.Connection, chat_id: str, action: str, goal_id: str | None,
               value: str | None, now: float, quoted_due: str | None = None) -> str:
    rows = conn.execute(
        "SELECT * FROM goals WHERE chat_id=? AND (? IS NULL OR id=?) LIMIT 2",
        (chat_id, goal_id, goal_id),
    ).fetchall()
    if not rows:
        return "I couldn't find that goal in this chat."
    if len(rows) > 1:
        return "Use the goal number from 'What are my goals?'"
    row = rows[0]
    goal_id = row["id"]
    if quoted_due and (row["last_due"] is None or quoted_due != _utc_label(row["last_due"])):
        return "That check-in has expired. Use 'update goal' with the goal number and your next step."
    if action in {"stop", "remove"} and value is not None:
        return f"To {action} it, send '{action} goal {goal_id}'."
    if action == "remove":
        conn.execute("DELETE FROM goals WHERE id=?", (goal_id,))
        return f"Removed goal {goal_id} and its check-ins."
    if action == "stop":
        conn.execute(
            "UPDATE goals SET due=NULL, weekly=0, last_due=NULL, sending=0, checkin_issue=NULL WHERE id=?",
            (goal_id,),
        )
        return f"Stopped check-ins for goal {goal_id}."

    value = (value or "").strip()
    if action == "schedule":
        match = _DATE.fullmatch(value)
        if match:
            try:
                due = int(datetime.fromisoformat(match[1].upper()).timestamp())
                _utc_label(due)
            except (ValueError, OverflowError, OSError):
                match = None
        if not match or due <= now:
            return f"Please give a future check-in time as {_TIME_FORMAT}."
        weekly = bool(match[2])
        conn.execute(
            "UPDATE goals SET due=?, weekly=?, last_due=NULL, sending=0, checkin_issue=NULL WHERE id=?",
            (due, weekly, goal_id),
        )
        cadence = " (weekly at this UTC time)" if weekly else ""
        return f"Check-in for goal {goal_id} scheduled for {_utc_label(due)}{cadence}."
    if not 1 <= len(value) <= 240 or not value.isprintable():
        return "Please give a single line of 1 to 240 characters."
    if action == "rename":
        if not conn.execute("UPDATE OR IGNORE goals SET title=? WHERE id=?", (value, goal_id)).rowcount:
            return "You already have a goal with that name."
        return f"Renamed goal {goal_id} to {value}."
    conn.execute("UPDATE goals SET step=? WHERE id=?", (value, goal_id))
    return f"Updated goal {goal_id}. Next step — {value}."


class GoalScheduler:
    def __init__(
        self, data_dir: Path, deliver: Callable[[str, str], Awaitable[None]],
        *, now: Callable[[], float] = time.time,
    ) -> None:
        self.db = _open(data_dir)
        self.deliver = deliver
        self.now = now
        self.cron = CronService(data_dir / "nb" / "goals-cron" / "jobs.json", on_job=self.run_due)

    async def start(self) -> None:
        await self.cron.start()
        self.cron.register_system_job(CronJob(
            id="hearth-goal-check-ins", name="Goal check-ins",
            schedule=CronSchedule(kind="cron", expr="* * * * *", tz="UTC"),
            payload=CronPayload(kind="system_event", message="Check for due goals"),
        ))

    async def run_due(self, _job: CronJob) -> None:
        with self.db.lock:
            ids = self.db.conn.execute(
                "SELECT id FROM goals WHERE due<=? ORDER BY due, id", (self.now(),)
            ).fetchall()
        for (goal_id,) in ids:
            with _transaction(self.db) as conn:
                now = int(self.now())
                row = conn.execute(
                    "SELECT * FROM goals WHERE id=? AND due<=?", (goal_id, now)
                ).fetchone()
                if row is None:
                    continue
                due = row["due"]
                weekly = bool(row["weekly"])
                if now >= due + _CATCH_UP:
                    issue = "A previous check-in was missed" if weekly else "Check-in was missed"
                    if row["sending"]:
                        issue = "A check-in could not be confirmed"
                    elif row["checkin_issue"] == _FAILED:
                        issue = "A check-in could not be delivered"
                    latest = due + ((now - due) // _WEEK) * _WEEK if weekly else due
                    catch_up = weekly and now < latest + _CATCH_UP
                    next_due = latest + _WEEK if weekly else None
                    conn.execute(
                        "UPDATE goals SET due=?, sending=0, checkin_issue=? WHERE id=?",
                        (latest if catch_up else next_due, issue, goal_id),
                    )
                    if not catch_up:
                        continue
                    due = latest
                elif row["sending"]:
                    continue
                # Persist the attempt before I/O. After an interrupted send, its
                # outcome is unknown, so this slot cannot be safely sent again.
                conn.execute(
                    "UPDATE goals SET sending=1 WHERE id=?", (goal_id,),
                )
            body = (
                f"Goal {goal_id} check-in ({_utc_label(due)})\n"
                f'{row["title"]}\nNext step — {row["step"]}\n'
                "How is it going? Reply with your next step to update the plan."
            )
            try:
                async with asyncio.timeout(30):
                    await self.deliver(row["chat_id"], sanitize_assistant_reply(body))
            except (TimeoutError, GoalDeliveryUnconfirmed):
                _LOG.warning("Could not confirm goal check-in delivery")
            except Exception:
                _LOG.warning("Could not deliver a goal check-in")
                with _transaction(self.db) as conn:
                    conn.execute(
                        "UPDATE goals SET sending=0, checkin_issue=? WHERE id=? AND due=? AND sending=1",
                        (_FAILED, goal_id, due),
                    )
            else:
                with _transaction(self.db) as conn:
                    conn.execute(
                        "UPDATE goals SET due=?, last_due=?, sending=0, "
                        "checkin_issue=CASE WHEN checkin_issue=? THEN NULL ELSE checkin_issue END "
                        "WHERE id=? AND due=? AND sending=1",
                        (due + _WEEK if weekly else None, due, _FAILED, goal_id, due),
                    )


_scheduler: GoalScheduler | None = None


async def ensure_goal_cron(data_dir: Path, deliver: Callable[[str, str], Awaitable[None]]) -> None:
    global _scheduler
    if _scheduler is None:
        scheduler = GoalScheduler(data_dir, deliver)
        try:
            await scheduler.start()
        except BaseException:
            scheduler.cron.stop()
            raise
        _scheduler = scheduler


def stop_goal_cron() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.cron.stop()
        _scheduler = None
