"""One plain-English list of everything Hearth does on its own for a person (HEA-495).

Each source turns its own stored jobs into ``Item`` rows; nothing is copied, so the feature stays the owner
of its data. Only rows of the asking chat, and of the asking user where a source stores one, are read.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from zoneinfo import ZoneInfo

from hearth_nb.reminders.runtime import default_user_timezone
from hearth_nb.scheduled_tasks.schedule import _clock, slot_time
from hearth_nb.scheduled_tasks.store import ScheduledJob
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.store.db import get_hearth_db, resolve_hearth_db_path

logger = logging.getLogger(__name__)

FLAG = "HEARTH_NB_ROUTINE_MANAGER_ENABLED"
clock = time.time
ALL = frozenset({"pause", "resume", "reschedule", "delete"})
_OUTCOMES = {"update": "had an update for you", "nothing": "nothing new", "failed": "couldn't check"}
_EMPTY = ("I'm not watching or running anything for you yet. To start, try: "
          "\"Every weekday at 8am, tell me what's on my calendar.\"")
_PRIVATE = "Ask me in a private chat, so only you see and change what I do for you."

_POLITE = r"^\s*(?:please\s+)?(?:(?:can|could|would)\s+you\s+(?:please\s+)?)?"
_LIST = re.compile(
    _POLITE + r"(?:what(?:\s+(?:all|else))?\s+(?:are\s+you|you(?:['’]re|\s+are))\s+(?:watching|monitoring|tracking|keeping\s+an\s+eye\s+on)"
    r"(?:\s+(?:out\s+)?for\s+me)?(?:\s+(?:right\s+)?now)?"
    r"|what\s+(?:routines|triggers|watches|alerts)(?:\s+and\s+(?:routines|triggers|watches|alerts))*\s+(?:do\s+i\s+have|are\s+(?:on|set\s+up|running))"
    r"|what\s+(?:do|are)\s+you\s+(?:do|doing|run|running)\s+(?:for\s+me\s+)?(?:on\s+your\s+own|automatically|in\s+the\s+background)(?:\s+for\s+me)?"
    r"|(?:show|list)\s+(?:me\s+)?everything\s+you(?:['’]re|\s+are)\s+(?:watching|doing|running)(?:\s+for\s+me)?)[\s?.!]*$", re.I)


@dataclass(frozen=True)
class Item:
    """``key`` is ``kind:id``. ``job`` holds the schedule when the item can move to a new time."""

    key: str
    what: str
    when: str
    paused: bool = False
    next_s: float | None = None
    last: str = ""
    can: frozenset[str] = ALL
    job: ScheduledJob | None = None

    @property
    def ref(self) -> str:
        return self.key.partition(":")[2]


@dataclass(frozen=True)
class Owner:
    data_dir: Path
    chat_id: str
    user_id: str


def routine_manager_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(FLAG)


def _when(seconds: float, tz: str | None = None) -> str:
    local = datetime.fromtimestamp(seconds, ZoneInfo(tz or default_user_timezone()))
    return f"{local:%a %b} {local.day} at {_clock(local.hour, local.minute)}"


def _outcomes(data_dir: Path) -> Any:
    db = get_hearth_db(data_dir)
    # Created on first use (like page_watches): flag off leaves hearth.db untouched.
    with db.lock, db.conn as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS proactive_outcomes (key TEXT PRIMARY KEY, at REAL NOT NULL, outcome TEXT NOT NULL)")
    return db


def record_outcome(data_dir: Path, key: str, outcome: Literal["update", "nothing", "failed"], at: float) -> None:
    """Remember how the latest run went. Never raises: a run must not fail over its own record."""
    if not routine_manager_enabled():
        return
    try:
        db = _outcomes(data_dir)
        with db.lock, db.conn as conn:
            conn.execute("INSERT OR REPLACE INTO proactive_outcomes VALUES (?,?,?)", (key, at, outcome))
    except Exception as exc:  # noqa: BLE001
        logger.warning("run outcome not saved: %s", type(exc).__name__)


def _last(owner: Owner, key: str) -> str:
    db = _outcomes(owner.data_dir)
    with db.lock:
        row = db.conn.execute("SELECT at, outcome FROM proactive_outcomes WHERE key=?", (key,)).fetchone()
    return f"{_when(row['at'])}, {_OUTCOMES[row['outcome']]}" if row else ""


def _next(job: ScheduledJob, now: float) -> float:
    base = max(now, ((job.paused_until_ms or 0) - 1) / 1000)
    return slot_time(job.cron_expr, datetime.fromtimestamp(base, ZoneInfo(job.tz)), forward=True, anchor_ms=job.anchor_ms).timestamp()


def _plan(cron: str, tz: str, label: str) -> ScheduledJob:
    """A schedule in the shape ``routines.edit_job`` edits, for sources that store it differently."""
    return ScheduledJob("", "", cron, tz, label, "x", 0, None)


# Sources. Each has items(owner, now).


class _Scheduled:
    kind = "scheduled"

    def items(self, owner: Owner, now: float) -> list[Item]:
        from hearth_nb.scheduled_tasks import scheduled_tasks_enabled
        from hearth_nb.scheduled_tasks.access import open_store

        out = []
        for job in open_store(owner.data_dir).list_for_chat(owner.chat_id) if scheduled_tasks_enabled() else ():
            key, safe = f"{self.kind}:{job.id}", job.has_safe_text()
            paused = job.paused_until_ms == -1 or (job.paused_until_ms or 0) > now * 1000
            out.append(Item(key, job.request_text if safe else "Routine with hidden or sensitive text", job.schedule_text, paused,
                            None if job.paused_until_ms == -1 else _next(job, now), _last(owner, key),
                            ALL if safe else frozenset({"pause", "delete"}), job))
        return out


class _Watch:
    kind = "watch"

    def items(self, owner: Owner, now: float) -> list[Item]:
        from hearth_nb.watch.privacy import redact_watch_text, watch_url_label
        from hearth_nb.watch.service import PAUSED, describe, get_watch_service, watch_cadence, watch_page_enabled

        out = []
        for row in get_watch_service(SimpleNamespace(data_dir=owner.data_dir)).list_for_chat(owner.chat_id) if watch_page_enabled() else ():
            key, paused = f"{self.kind}:{row['id']}", row["next_check"] >= PAUSED
            what = f"Watch {watch_url_label(row['url'])} for {describe(row['kind'], row['value'], bool(row['price']))}"
            saved = json.loads(row["schedule"]) if row["schedule"] else None
            job = _plan(saved["cron_expr"], saved["tz"], saved["label"]) if saved else _plan("0 0 * * *", default_user_timezone(), "Every day at 12:00 AM")
            when = watch_cadence(row["schedule"], row["interval_min"])
            out.append(Item(key, redact_watch_text(what), when[:1].upper() + when[1:], paused,
                            None if paused else max(now, row["next_check"]), _last(owner, key), ALL, job))
        return out


class _Briefing:
    kind = "briefing"

    def items(self, owner: Owner, now: float) -> list[Item]:
        from hearth_nb.briefing.runtime import SQLiteBriefingStore, nb_briefing_enabled

        row = SQLiteBriefingStore(resolve_hearth_db_path(owner.data_dir)).get() if nb_briefing_enabled() else None
        if row is None or row.chat_id != owner.chat_id:
            return []
        job = _plan(f"{row.minute} {row.hour} * * *", row.tz, f"Every day at {_clock(row.hour, row.minute)}")
        fired = row.last_fired_local_date or ""
        last = f"{datetime.fromisoformat(fired):%a %b} {int(fired[-2:])}, sent" if re.fullmatch(r"\d{4}-\d\d-\d\d", fired) else ""
        return [Item(f"{self.kind}:daily", "Your daily briefing", job.schedule_text, not row.enabled,
                     _next(job, now) if row.enabled else None, last, ALL, job)]


class _Taught:
    kind = "routine"

    def _routines(self, owner: Owner) -> Any:
        from hearth_nb.skills.routines import Routines

        return Routines(owner.data_dir)

    def items(self, owner: Owner, now: float) -> list[Item]:
        from hearth_nb.skills.registry import SkillStatus
        from hearth_nb.skills.routines import _DAYS, routines_enabled

        if not routines_enabled():
            return []
        out, routines = [], self._routines(owner)
        for rec, spec in routines._mine(owner.chat_id):
            if rec.status == SkillStatus.DRAFT:
                continue
            on = routines._spec(rec) is not None
            when, next_s = f"When you say \"{spec.phrase}\"", None
            if spec.hour is not None:
                day = "*" if spec.weekday is None else str((spec.weekday + 1) % 7)
                label = "day" if spec.weekday is None else _DAYS[spec.weekday].capitalize()
                when = f"Every {label} at {_clock(spec.hour, spec.minute)}"
                next_s = _next(_plan(f"{spec.minute} {spec.hour} * * {day}", default_user_timezone(), when), now) if on else None
            ran = routines._sql("SELECT ran_at, action_ok FROM routine_runs WHERE skill_id=? AND chat_id=? ORDER BY ran_at DESC LIMIT 1",
                                (rec.skill_id, owner.chat_id))
            last = f"{_when(datetime.fromisoformat(ran[0][0]).timestamp())}, {'done' if ran[0][1] else 'could not finish'}" if ran else ""
            out.append(Item(f"{self.kind}:{rec.skill_id}", rec.name, when, not on, next_s, last, ALL - {"reschedule"}))
        return out


class _FollowUp:
    kind = "followup"

    def items(self, owner: Owner, now: float) -> list[Item]:
        from hearth_nb import follow_through

        if not follow_through.enabled() or not owner.user_id:
            return []
        with follow_through._store(owner.data_dir) as conn:
            rows = conn.execute("SELECT * FROM follow_through_items WHERE chat=? AND user_id=? AND closed=0 AND remind_at>0 ORDER BY id",
                                (owner.chat_id, owner.user_id)).fetchall()
        return [Item(f"{self.kind}:{row['id']}", f"Remind you about: {row['title']}", "Once", next_s=row["remind_at"] / 1000,
                     can=frozenset({"reschedule", "delete"}), job=_plan("0 0 * * *", default_user_timezone(), "Every day at 12:00 AM"))
                for row in rows]


class _Package:
    kind = "package"

    def items(self, owner: Owner, now: float) -> list[Item]:
        from hearth_nb import package_tracking as packages

        if not packages.package_tracking_enabled():
            return []
        with packages.closing(packages._db(owner.data_dir)) as db:
            rows = db.execute("SELECT * FROM packages WHERE chat_id=? AND watching=1 ORDER BY since", (owner.chat_id,)).fetchall()
        return [Item(f"{self.kind}:{row['number']}", f"Track package {row['number']}", "Every 30 minutes until it is delivered",
                     last=row["state"] or "", can=frozenset({"delete"})) for row in rows]


class _Goal:
    kind = "goal"

    def items(self, owner: Owner, now: float) -> list[Item]:
        from hearth_nb import goals
        from hearth_nb.flags import goals_enabled

        if not goals_enabled():
            return []
        with goals._transaction(goals._open(owner.data_dir)) as conn:
            rows = conn.execute("SELECT * FROM goals WHERE chat_id=? AND due IS NOT NULL ORDER BY id", (owner.chat_id,)).fetchall()
        return [Item(f"{self.kind}:{row['id']}", f"Check in on your goal: {row['title']}", "Every week" if row["weekly"] else "Once",
                     next_s=row["due"], can=frozenset({"delete"})) for row in rows]


SOURCES: tuple[Any, ...] = (_Scheduled(), _Watch(), _Briefing(), _Taught(), _FollowUp(), _Package(), _Goal())


def list_items(owner: Owner) -> list[Item]:
    now = clock()
    return [replace(item, what=redact_secrets(" ".join(item.what.split()))) for source in SOURCES for item in source.items(owner, now)]


def describe_item(item: Item) -> str:
    text = f"{item.what}. {item.when}."
    if item.paused:
        text += f" Paused until {_when(item.next_s)}." if item.next_s else " Paused."
    elif item.next_s:
        text += f" Next: {_when(item.next_s)}."
    return text + (f" Last: {item.last}." if item.last else " Hasn't run yet." if item.when != "Once" else "")


def manager_turn_should_run(text: str) -> bool:
    return routine_manager_enabled() and _LIST.match(text or "") is not None


def handle_manager_turn(*, owner: Owner) -> str:
    if owner.chat_id.startswith("-"):
        return _PRIVATE
    items = list_items(owner)
    lines = "\n".join(f"{n}. {describe_item(item)}" for n, item in enumerate(items, 1))
    return f"Here's what I'm doing for you:\n{lines}" if items else _EMPTY
