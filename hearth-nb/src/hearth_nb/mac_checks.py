"""The early-meeting check a Mac chat can turn on: "a heads-up the night before if I start before 9" (HEA-509).

A chat can also hold one weekday reminder routine ("remind me every weekday at 9 AM to water the basil", HEA-649).
It follows the same rules: proposed until the user says yes in that chat, then ``tick`` adds one update to that chat.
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
import time
import uuid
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
from hearth_nb.store.db import get_hearth_db

logger = logging.getLogger(__name__)

FLAG = "HEARTH_NB_MAC_CHECKS_ENABLED"
SNAPSHOT = "mac-checks.json"
_TICK_S = 30
_RETRY_S = 300
_KEEP_UPDATES_S = 30 * 86_400
_DEFAULT_AT = "19:00"
_STARTER_BEFORE = "09:00"
_STARTER_SUGGESTION = "early_meeting"
_MAX_TEXT = 2000
_MAX_TASK = 100
_YES = {"yes", "yes please", "ok", "okay", "sure", "turn it on", "turn on", "yes turn it on"}
_NO = {"no", "no thanks", "leave it off", "not now", "cancel"}
_CHOOSE_CALENDAR = "Choose a calendar for Hearth in Connections, then ask me again. Nothing is turned on yet."
_CALENDAR_CHANGED = "The calendar chosen in Connections changed. Resume this check to use the new one."
_CHANGED = "That reminder changed just now, so I did nothing. Ask me again."
_REPLACED = " This replaces the other proposal I made earlier in this chat, which is now dropped."
_TIME = r"^(?:(?:[01][0-9]|2[0-3]):[0-5][0-9])?$"
clock = time.time


class _Request(BaseModel):
    """Every field is required: qwen4 leaves out fields that have a default."""

    model_config = ConfigDict(extra="forbid")
    operation: Literal["create", "change", "pause", "resume", "remove", "none", "remind", "list_reminders", "stop_reminder"]
    check_time: str = Field(pattern=_TIME)
    meeting_before: str = Field(pattern=_TIME)
    # Older scripted reads leave this out; the model is still asked for it (see ``_schema``).
    task: str = ""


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
    # Reminder rows share the table, and Debug (HEA-510) decodes every row as a Check, so it must accept them.
    task: str = ""
    id: str = ""


@dataclass(frozen=True)
class Routine:
    """One weekday reminder per chat. ``task`` is display text only; nothing ever runs it."""

    chat: str
    state: Literal["proposed", "on"]
    at: str
    task: str
    next_day: str = ""
    id: str = ""  # one per proposal, so a replacement never shares a day's update with the routine it replaced
    # Unused; these keep the stored row readable as a Check by the Debug report.
    before: str = ""
    calendar_id: str = ""
    calendar: str = ""


def enabled() -> bool:
    return flag_env_value(FLAG)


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


def run_id(chat: str, day: str) -> str:
    """One day's look for one chat, from the calendar read to the notification. It says nothing about either."""
    return hashlib.sha256(f"{chat}/{day}".encode()).hexdigest()[:12]


def _task_text(raw: str) -> str:
    return redact_reply(" ".join(raw.split()))[:_MAX_TASK]


def _next_weekday(now: datetime, at: str) -> str:
    """The next Monday-to-Friday slot at ``at`` that is still ahead of ``now``."""
    day = now.date()
    while day.weekday() > 4 or _slot(day, at, now.tzinfo).timestamp() <= now.timestamp():
        day += timedelta(days=1)
    return day.isoformat()


def _routine_rule(routine: Routine) -> str:
    return f"Every weekday at {_spoken(routine.at)} I'll remind you here: {routine.task}."


def _next_line(check: Check, now: datetime) -> str:
    day = date.fromisoformat(check.next_day)
    when = {0: "today", 1: "tomorrow"}.get((day - now.date()).days, f"{day:%A, %B} {day.day}")
    return f"{when} at {_spoken(check.at)}"


def _rule(check: Check) -> str:
    return f"I'll look at {check.calendar} every day at {_spoken(check.at)} and tell you here if your first meeting the next day starts before {_spoken(check.before)}."


_ROUTINE = "routine/"  # reminders share the mac_checks table under this key prefix, so no new table needs an export decision


def _drop_proposal(conn: Any, key: str) -> bool:
    return conn.execute("DELETE FROM mac_checks WHERE chat=? AND json_extract(body, '$.state')='proposed'", (key,)).rowcount == 1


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
        return [Check(**json.loads(row["body"])) for row in self._rows("SELECT body FROM mac_checks WHERE chat NOT LIKE 'routine/%' ORDER BY chat")]

    def save(self, check: Check) -> None:
        self._write("INSERT OR REPLACE INTO mac_checks VALUES (?,?)", (check.chat, json.dumps(asdict(check))))

    def add(self, check: Check) -> bool:
        return self._write("INSERT OR IGNORE INTO mac_checks VALUES (?,?)",
                           (check.chat, json.dumps(asdict(check)))) == 1

    def remove(self, chat: str) -> None:
        self._write("DELETE FROM mac_checks WHERE chat=?", (chat,))

    def routine(self, chat: str) -> Routine | None:
        rows = self._rows("SELECT body FROM mac_checks WHERE chat=?", (_ROUTINE + chat,))
        return Routine(**json.loads(rows[0]["body"])) if rows else None

    def routines(self) -> list[Routine]:
        return [Routine(**json.loads(row["body"])) for row in self._rows("SELECT body FROM mac_checks WHERE chat LIKE 'routine/%' ORDER BY chat")]

    @staticmethod
    def _swap(conn: Any, before: Routine | None, after: Routine | None) -> bool:
        chat, new, old = _ROUTINE + (before or after).chat, json.dumps(asdict(after)) if after else "", json.dumps(asdict(before)) if before else ""
        if before is None:
            sql, args = "INSERT OR IGNORE INTO mac_checks VALUES (?,?)", (chat, new)
        elif after is None:
            sql, args = "DELETE FROM mac_checks WHERE chat=? AND body=?", (chat, old)
        else:
            sql, args = "UPDATE mac_checks SET body=? WHERE chat=? AND body=?", (new, chat, old)
        return conn.execute(sql, args).rowcount == 1

    def swap_routine(self, before: Routine | None, after: Routine | None) -> bool:
        """Change this chat's routine only while it is still exactly ``before`` (None: none yet). ``after`` None removes it."""
        with self._db.lock, self._db.conn as conn:
            return self._swap(conn, before, after)

    def propose_routine(self, before: Routine | None, proposal: Routine) -> tuple[bool, bool]:
        """Store the reminder proposal and drop this chat's waiting check proposal in one transaction: (stored, replaced)."""
        with self._db.lock, self._db.conn as conn:
            if not self._swap(conn, before, proposal):
                return False, False
            return True, _drop_proposal(conn, proposal.chat)

    def propose_check(self, check: Check) -> bool:
        """Store the check proposal and drop this chat's waiting reminder proposal in one transaction. True if one was dropped."""
        with self._db.lock, self._db.conn as conn:
            conn.execute("INSERT OR REPLACE INTO mac_checks VALUES (?,?)", (check.chat, json.dumps(asdict(check))))
            return _drop_proposal(conn, _ROUTINE + check.chat)

    def drop_routine_proposal(self, chat: str) -> None:
        with self._db.lock, self._db.conn as conn:
            _drop_proposal(conn, _ROUTINE + chat)

    def drop_check_proposal(self, chat: str) -> None:
        with self._db.lock, self._db.conn as conn:
            _drop_proposal(conn, chat)

    def finish_routine(self, before: Routine, after: Routine, text: str, now_s: float, day: str) -> None:
        """Move to the next weekday and store the one update for ``day``, unless the user changed the routine meanwhile."""
        with self._db.lock, self._db.conn as conn:
            changed = conn.execute("UPDATE mac_checks SET body=? WHERE chat=? AND body=?",
                                   (json.dumps(asdict(after)), _ROUTINE + before.chat, json.dumps(asdict(before)))).rowcount
            if changed and text:
                conn.execute("INSERT OR IGNORE INTO mac_check_updates VALUES (?,?,?,?)", (before.chat, "-".join(filter(None, ("routine", before.id, day))), text, now_s))

    def beat(self, now_s: float) -> None:
        self._write("INSERT OR REPLACE INTO mac_check_beat VALUES (1,?)", (now_s,))

    def finish(self, before: Check, after: Check, text: str, now_s: float, steps: list[tuple[str, str]]) -> None:
        """Store the result and the day's one update together, unless the user changed the check meanwhile.

        ``steps`` are fixed words for the Debug panel (HEA-510), never what the calendar or the update said."""
        with self._db.lock, self._db.conn as conn:
            changed = conn.execute("UPDATE mac_checks SET body=? WHERE chat=? AND body=?",
                                   (json.dumps(asdict(after)), before.chat, json.dumps(asdict(before)))).rowcount
            if not changed:
                steps = [step for step in steps if step[0] == "source"] + [("decision", "superseded")]
            elif text:
                added = conn.execute("INSERT OR IGNORE INTO mac_check_updates VALUES (?,?,?,?)", (before.chat, before.next_day, text, now_s)).rowcount
                steps = [*steps, ("update", "stored" if added else "duplicate")]
            conn.executemany("INSERT INTO mac_check_runs VALUES (?,?,?,?,?)",
                             [(run_id(before.chat, before.next_day), before.chat, now_s, *step) for step in steps])

    def publish(self, now: datetime) -> None:
        """Write what the app shows. A reader sees the old file or the new one, never half of one."""
        for table, column in (("mac_check_updates", "created_s"), ("mac_check_runs", "at_s")):
            self._write(f"DELETE FROM {table} WHERE {column}<?", (now.timestamp() - _KEEP_UPDATES_S,))
        checks = [{"chat": c.chat, "state": c.state, "summary": _rule(c), "note": c.note, "can_resume": c.state == "paused" or c.note == _CALENDAR_CHANGED,
                   "next": _next_line(c, now) if c.state == "on" else ""} for c in self.all()]
        updates = [{"id": f"{row['chat']}/{row['day']}", "chat": row["chat"], "text": row["text"], "run": run_id(row["chat"], row["day"])}
                   for row in self._rows("SELECT * FROM mac_check_updates ORDER BY created_s")]
        # Only confirmed routines are listed; a proposal is not scheduled and not shown as active.
        routines = [{"chat": r.chat, "task": r.task, "summary": _routine_rule(r), "next": f"{date.fromisoformat(r.next_day):%A} at {_spoken(r.at)}"}
                    for r in self.routines() if r.state == "on"]
        body = json.dumps({"checks": checks, "updates": updates, "routines": routines})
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
    schema = _Request.model_json_schema()
    schema["required"] = list(schema["properties"])  # qwen4 leaves out fields that have a default
    return await research_ollama.ollama_json_chat(
        settings, schema=schema, model_cls=_Request, timeout_seconds=30,
        system=(
            "Hearth can run one kind of check: each day at check_time it looks at the next day's calendar and tells the user if their "
            "first meeting starts before meeting_before. Classify the user's message. create: they ask for that heads-up. "
            "change: they want a different time for the current check. pause, resume, remove: they want that done to the current check. "
            "remind: they ask to be reminded every weekday at a time; task is the short thing to remind them of and check_time is that time. "
            "list_reminders: they ask what reminders they have. stop_reminder: they want a weekday reminder stopped; task is a word naming it. "
            "none: only when it is something else, such as a question about their calendar, a one-time reminder, or any other kind of check or condition. "
            "Times are 24-hour HH:MM and only what the user said; use an empty string for a time or task they did not say. "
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
    if action == "say":
        text = str(payload.get("text") or "")
        words = " ".join(text.casefold().replace(",", " ").split()).strip(" .!")
        routine = store.routine(chat)
        if routine is not None and routine.state == "proposed" and words in _YES | _NO:
            reply = _answer_routine(store, routine, words in _YES, now)
            store.publish(now)
            return {"reply": reply}
        if check is not None and check.state == "proposed" and words in _YES | _NO:
            action = "approve" if words in _YES else "decline"
        else:
            request = await _read(settings, text, check)
            # A "yes" only answers the very next message. Any other turn lets a waiting reminder proposal go.
            action = request.operation if request else "none"
            if routine is not None and routine.state == "proposed" and action not in ("remind", "create") and not (action == "change" and check is None):
                store.swap_routine(routine, None)
            if action == "none":
                return {"reply": ""}
            if action in ("remind", "list_reminders", "stop_reminder"):
                reply = _routine(store, chat, request, now, text)
                store.publish(now)
                return {"reply": reply}
            if action == "change" and check is None:
                action = "create"
            if action in ("create", "change"):
                return {"reply": _set(store, chat, check, request, now)}
    reply, outcome = _apply(store, chat, check, action, now)
    if not card_action or outcome == "changed":
        store.publish(now)
    return {"reply": reply, "outcome": outcome} if card_action else {"reply": reply}


_FILLER = frozenset("stop cancel delete remove end turn off my the a an reminder reminders routine remind me please about to for of i no longer want dont don t need it".split())


def _stop_matches(task: str, text: str, target: str) -> bool:
    """The reminder is named unambiguously: the classifier's target sits inside its task and every other word the person said is in it too."""
    remaining = iter(re.findall(r"\w+", task.casefold()))
    spoken = [word for word in re.findall(r"\w+", text.casefold()) if word not in _FILLER]
    # In order: "walk from work to home" is not the reminder "walk from home to work".
    return bool(spoken) and _mentions(task.casefold(), target.casefold()) and all(word in remaining for word in spoken)


def _routine(store: CheckStore, chat: str, request: _Request, now: datetime, text: str = "") -> str:
    routine = store.routine(chat)
    active = routine if routine is not None and routine.state == "on" else None
    if request.operation != "remind" or active is not None:
        store.drop_check_proposal(chat)  # no new proposal this turn, so a waiting check must not answer the next "yes"
    if request.operation == "list_reminders":
        if active is None:
            return "You have no reminders in this chat."
        return f"{_routine_rule(active)} Next: {date.fromisoformat(active.next_day):%A} at {_spoken(active.at)}."
    task = _task_text(request.task)
    if request.operation == "stop_reminder":
        if active is not None and not task:
            return "Which reminder should I stop? Say what it's for, like \"stop my basil reminder\"."
        if active is None or not _stop_matches(active.task, text, task):
            return "I couldn't find that reminder in this chat."
        if not store.swap_routine(active, None):
            return _CHANGED
        return f"Done. I stopped the reminder: {active.task}."
    if active is not None:
        return f"This chat already has a weekday reminder: {active.task}. Ask me to stop it first."
    if not request.check_time or not task:
        if routine is not None:
            store.swap_routine(routine, None)  # an unfinished ask is another turn, so the waiting proposal is dropped
        store.drop_check_proposal(chat)  # no new proposal this turn, so a waiting check must not answer the next "yes"
        return "What time, and what should I remind you of? For example: \"every weekday at 9 AM to water the basil\". Nothing is turned on yet."
    proposal = Routine(chat, "proposed", request.check_time, task, id=uuid.uuid4().hex[:8])
    stored, replaced = store.propose_routine(routine, proposal)
    if not stored:
        return _CHANGED
    return f"Here's the reminder I'd set up. {_routine_rule(proposal)} It's off until you turn it on.{_REPLACED if replaced else ''}"


def _mentions(text: str, part: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(part)}(?!\w)", text) is not None


def _answer_routine(store: CheckStore, routine: Routine, yes: bool, now: datetime) -> str:
    if not yes:
        return "OK, I left it off." if store.swap_routine(routine, None) else _CHANGED
    on = replace(routine, state="on", next_day=_next_weekday(now, routine.at))
    if not store.swap_routine(routine, on):
        return _CHANGED
    return f"It's on. Next reminder: {date.fromisoformat(on.next_day):%A} at {_spoken(on.at)}."


def _set(store: CheckStore, chat: str, check: Check | None, request: _Request, now: datetime) -> str:
    before = request.meeting_before or (check.before if check else "")
    if before in ("", "00:00"):
        store.drop_routine_proposal(chat)  # this turn ends with no new proposal, so an old "yes" must not revive the reminder
        return "How early is early? For example: \"if my first meeting starts before 9 AM\". Nothing is turned on yet."
    if check is not None and check.state != "proposed":
        # Already approved: a new time is the user's own instruction, for this chat's check only.
        store.drop_routine_proposal(chat)  # this turn ends with no new proposal
        check = replace(check, at=request.check_time or check.at, before=before)
        check = _scheduled(check, now) if check.state == "on" else check
        store.save(check)
        store.publish(now)
        tail = f"Next check: {_next_line(check, now)}." if check.state == "on" else "It's still paused."
        return f"Updated. {_rule(check)} {tail}"
    calendar_id, label = _chosen_calendar()
    if not calendar_id:
        store.drop_routine_proposal(chat)
        return _CHOOSE_CALENDAR
    check = Check(chat, "proposed", request.check_time or (check.at if check else _DEFAULT_AT), before, calendar_id, label)
    replaced = store.propose_check(check)
    store.publish(now)
    return f"Here's the check I'd set up. {_rule(check)} If nothing starts that early, I'll stay quiet. It's off until you turn it on.{_REPLACED if replaced else ''}"


def _apply(
    store: CheckStore, chat: str, check: Check | None, action: str, now: datetime,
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
            check = replace(check, calendar_id=calendar_id, calendar=label)
            store.save(check)
            return f"Your calendar choice changed, so please look again. {_rule(check)} It's off until you turn it on.", "changed"
        first = check.state == "proposed"
        check = _scheduled(replace(check, state="on", calendar_id=calendar_id, calendar=label), now)
        store.save(check)
        return f"It's on. {'First' if first else 'Next'} check: {_next_line(check, now)}, using {check.calendar}.", "changed"
    if action == "decline" and check.state == "proposed":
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
    for routine in store.routines():
        if routine.state != "on":
            continue
        # Days the Mac slept through are skipped, never sent late, but today's own slot still counts.
        day = max(date.fromisoformat(routine.next_day), now.date())
        while day.weekday() > 4:
            day += timedelta(days=1)
        if day == now.date() and now.timestamp() >= _slot(day, routine.at, now.tzinfo).timestamp():
            after = replace(routine, next_day=_next_weekday(now, routine.at))
            store.finish_routine(routine, after, f"Reminder: {routine.task}", now.timestamp(), day.isoformat())
        elif day.isoformat() != routine.next_day:
            store.finish_routine(routine, replace(routine, next_day=day.isoformat()), "", now.timestamp(), day.isoformat())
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
