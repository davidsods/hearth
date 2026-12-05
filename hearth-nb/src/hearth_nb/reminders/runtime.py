"""SQLite reminders + nanobot cron delivery (HEA-146). EventKit mirror: later PR."""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Coroutine, Literal
from zoneinfo import ZoneInfo

from nanobot.agent.tools.base import Tool, ToolResult
from nanobot.cron.service import CronJobSkippedError, CronService
from nanobot.cron.types import CronJob, CronJobState, CronPayload, CronSchedule

logger = logging.getLogger(__name__)
ReminderStatus = Literal["pending", "fired", "completed", "canceled"]
_ACTIVE: ReminderService | None = None
_DISABLED = "Reminders are disabled (HEARTH_NB_REMINDERS_ENABLED=false)."
REMINDER_TOOL_NAMES = frozenset(
    {"add_reminder", "list_reminders", "update_reminder", "cancel_reminder", "complete_reminder"}
)


def nb_reminders_enabled() -> bool:
    raw = os.environ.get("HEARTH_NB_REMINDERS_ENABLED")
    return bool(raw and str(raw).strip().lower() in {"1", "true", "yes", "on"})


def default_user_timezone() -> str:
    return os.environ.get("HEARTH_USER_TIMEZONE", "").strip() or "America/Los_Angeles"


@dataclass(frozen=True)
class Reminder:
    id: str
    source_message_id: str
    chat_id: str
    text: str
    due_at_utc: str
    tz: str
    status: ReminderStatus
    created_at: str
    recurrence: str | None = None
    fired_at: str | None = None
    eventkit_id: str | None = None


@dataclass(frozen=True)
class ParsedDue:
    due_at_utc: datetime
    display_local: str


@dataclass(frozen=True)
class ReminderTurnContext:
    chat_id: str
    user_turn_text: str
    source_message_id: str | None = None


_TURN: ContextVar[ReminderTurnContext | None] = ContextVar("nb_rem_turn", default=None)


def set_reminder_turn_context(ctx: ReminderTurnContext | None) -> None:
    _TURN.set(ctx)


def get_reminder_turn_context() -> ReminderTurnContext | None:
    return _TURN.get()


def user_message_requests_reminder_action(text: str) -> bool:
    low = text.lower()
    return (
        "remind me" in low
        or ("reminder" in low and any(w in low for w in ("cancel", "complete", "list", "what")))
        or "what reminders do i have" in low
    )


def reminder_tool_allowlist(user_text: str) -> frozenset[str]:
    low = user_text.lower()
    if "what reminders" in low or "list reminders" in low:
        return frozenset({"list_reminders"})
    if "cancel" in low:
        return frozenset({"cancel_reminder", "list_reminders"})
    if "change" in low or "snooze" in low:
        return frozenset({"update_reminder", "list_reminders"})
    return frozenset({"add_reminder", "list_reminders"})


def resolve_due_time(
    *, user_text: str, due_iso: str | None, tz_name: str, reference_utc: datetime | None = None
) -> ParsedDue | str:
    if not due_iso and any(w in user_text.lower() for w in ("later", "soon", "sometime")):
        return "CLARIFY: What date and time should I set for this reminder?"
    if due_iso:
        try:
            dt = datetime.fromisoformat(due_iso.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZoneInfo(tz_name))
            loc = dt.astimezone(ZoneInfo(tz_name))
            return ParsedDue(
                due_at_utc=dt.astimezone(timezone.utc),
                display_local=loc.strftime("%a %b %d, %Y at %I:%M %p %Z"),
            )
        except ValueError:
            pass
    m = re.search(r"\bat\s+(\d{1,2})\b", user_text, re.I)
    if m:
        ref = (reference_utc or datetime.now(timezone.utc)).astimezone(ZoneInfo(tz_name))
        hour = int(m.group(1))
        cand = datetime.combine(ref.date(), dt_time(hour=hour), tzinfo=ZoneInfo(tz_name))
        if cand <= ref:
            cand += timedelta(days=1)
        return ParsedDue(due_at_utc=cand.astimezone(timezone.utc), display_local=cand.isoformat())
    return "CLARIFY: What date and time should I set for this reminder?"


def format_reminder_list(items: list[Reminder], *, tz_name: str) -> str:
    if not items:
        return "No open reminders."
    lines = [f"- {r.text} (id={r.id[:8]})" for r in items]
    return f"{len(items)} reminder(s):\n" + "\n".join(lines)


class SQLiteReminderStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._c = sqlite3.connect(path, check_same_thread=False)
        self._c.row_factory = sqlite3.Row
        with self._lock:
            self._c.execute(
                "CREATE TABLE IF NOT EXISTS reminders (id TEXT PRIMARY KEY,"
                " source_message_id TEXT UNIQUE, chat_id TEXT, text TEXT, due_at_utc TEXT,"
                " tz TEXT, status TEXT, created_at TEXT, recurrence TEXT, fired_at TEXT,"
                " eventkit_id TEXT)"
            )
            self._c.commit()

    def close(self) -> None:
        self._c.close()

    def _one(self, row: sqlite3.Row | None) -> Reminder | None:
        if row is None:
            return None
        return Reminder(
            id=row["id"],
            source_message_id=row["source_message_id"],
            chat_id=row["chat_id"],
            text=row["text"],
            due_at_utc=row["due_at_utc"],
            tz=row["tz"],
            status=row["status"],
            created_at=row["created_at"],
        )

    def get_by_source_message(self, sid: str) -> Reminder | None:
        with self._lock:
            return self._one(
                self._c.execute("SELECT * FROM reminders WHERE source_message_id=?", (sid,)).fetchone()
            )

    def list_for_chat(self, chat_id: str) -> list[Reminder]:
        with self._lock:
            rows = self._c.execute(
                "SELECT * FROM reminders WHERE chat_id=? AND status='pending' ORDER BY due_at_utc",
                (str(chat_id),),
            ).fetchall()
        return [self._one(r) for r in rows if r]

    def find_match(self, chat_id: str, needle: str) -> Reminder | None:
        with self._lock:
            row = self._c.execute(
                "SELECT * FROM reminders WHERE chat_id=? AND status='pending' AND text LIKE ? "
                "ORDER BY created_at DESC LIMIT 1",
                (str(chat_id), f"%{needle.strip()}%"),
            ).fetchone()
        return self._one(row)

    def get(self, rid: str) -> Reminder | None:
        with self._lock:
            return self._one(self._c.execute("SELECT * FROM reminders WHERE id=?", (rid,)).fetchone())

    def upsert(self, r: Reminder) -> Reminder:
        with self._lock:
            self._c.execute(
                "INSERT INTO reminders (id,source_message_id,chat_id,text,due_at_utc,tz,status,created_at) "
                "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(source_message_id) DO UPDATE SET "
                "text=excluded.text, due_at_utc=excluded.due_at_utc, status=excluded.status",
                (r.id, r.source_message_id, r.chat_id, r.text, r.due_at_utc, r.tz, r.status, r.created_at),
            )
            self._c.commit()
        return self.get(r.id) or r

    def mark_fired(self, rid: str) -> bool:
        with self._lock:
            cur = self._c.execute(
                "UPDATE reminders SET status='fired' WHERE id=? AND status='pending'", (rid,)
            )
            self._c.commit()
            return cur.rowcount > 0

    def set_status(self, rid: str, status: str) -> None:
        with self._lock:
            self._c.execute("UPDATE reminders SET status=? WHERE id=?", (status, rid))
            self._c.commit()

    def list_pending(self) -> list[Reminder]:
        with self._lock:
            rows = self._c.execute("SELECT * FROM reminders WHERE status='pending'").fetchall()
        return [self._one(r) for r in rows if r]

    def new_id(self) -> str:
        return str(uuid.uuid4())


class ReminderService:
    def __init__(
        self,
        data_dir: Path,
        *,
        deliver: Callable[[str, str], Awaitable[None]] | None = None,
        now_ms: Callable[[], int] | None = None,
    ) -> None:
        nb = data_dir / "nb"
        nb.mkdir(parents=True, exist_ok=True)
        self.store = SQLiteReminderStore(nb / "reminders.db")
        self._cron = CronService(nb / "cron" / "jobs.json", on_job=self._on_job)
        self._deliver = deliver
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        await self._cron.start()
        known = {j.id for j in self._cron.list_jobs(include_disabled=True)}
        for r in self.store.list_pending():
            jid = f"hearth-rem-{r.id}"
            if jid not in known:
                self._schedule(r)
        self._started = True

    async def stop(self) -> None:
        if self._started:
            self._cron.stop()
            self.store.close()
            self._started = False

    def _schedule(self, r: Reminder) -> None:
        due_ms = int(datetime.fromisoformat(r.due_at_utc).astimezone(timezone.utc).timestamp() * 1000)
        now = self._now_ms()
        self._cron.register_system_job(
            CronJob(
                id=f"hearth-rem-{r.id}",
                name=f"reminder:{r.text[:32]}",
                schedule=CronSchedule(kind="at", at_ms=due_ms),
                payload=CronPayload(kind="system_event", message=f"Reminder: {r.text}", origin_chat_id=r.chat_id),
                state=CronJobState(next_run_at_ms=max(due_ms, now)),
                created_at_ms=now,
                updated_at_ms=now,
                delete_after_run=True,
            )
        )

    def unschedule(self, rid: str) -> None:
        self._cron.enable_job(f"hearth-rem-{rid}", False)

    async def _on_job(self, job: CronJob) -> None:
        if not job.id.startswith("hearth-rem-"):
            raise CronJobSkippedError("skip")
        rid = job.id.removeprefix("hearth-rem-")
        row = self.store.get(rid)
        if row is None or row.status != "pending" or not self.store.mark_fired(rid):
            raise CronJobSkippedError("done")
        if self._deliver:
            await self._deliver(row.chat_id, job.payload.message or row.text)

    async def create(
        self, *, chat_id: str, source_message_id: str, text: str, due: ParsedDue, tz: str
    ) -> tuple[Reminder, str]:
        if prev := self.store.get_by_source_message(source_message_id):
            return prev, f"Reminder already set: {prev.text} (understood {due.display_local})."
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        row = Reminder(
            id=self.store.new_id(),
            source_message_id=source_message_id,
            chat_id=str(chat_id),
            text=text.strip(),
            due_at_utc=due.due_at_utc.isoformat(),
            tz=tz,
            status="pending",
            created_at=now,
        )
        stored = self.store.upsert(row)
        self._schedule(stored)
        return stored, f"Reminder set for {due.display_local}: {stored.text}."


def get_reminder_service(settings: Any) -> ReminderService | None:
    global _ACTIVE
    if not nb_reminders_enabled():
        return None
    if _ACTIVE is None:
        _ACTIVE = ReminderService(settings.data_dir)
    return _ACTIVE


async def stop_reminder_cron() -> None:
    global _ACTIVE
    if _ACTIVE is not None:
        await _ACTIVE.stop()
        _ACTIVE = None


def reset_reminder_service_for_tests() -> None:
    global _ACTIVE
    _ACTIVE = None


def _svc() -> ReminderService:
    from hearth_nb.app import load_settings

    s = get_reminder_service(load_settings())
    if s is None:
        raise RuntimeError("no reminder service")
    return s


def _ctx() -> ReminderTurnContext:
    return get_reminder_turn_context() or ReminderTurnContext("hearth-nb", "")


async def _tool_list(**_k: Any) -> str:
    c = _ctx()
    return format_reminder_list(_svc().store.list_for_chat(c.chat_id), tz_name=default_user_timezone())


async def _tool_add(title: str, due_iso: str | None = None, **_k: Any) -> str:
    c = _ctx()
    if not c.source_message_id:
        return "TOOL_ERROR: Cannot create reminder without a source message id."
    tz = default_user_timezone()
    due = resolve_due_time(user_text=c.user_turn_text, due_iso=due_iso, tz_name=tz)
    if isinstance(due, str):
        return due.removeprefix("CLARIFY:").strip()
    _r, msg = await _svc().create(
        chat_id=c.chat_id, source_message_id=c.source_message_id, text=title, due=due, tz=tz
    )
    return msg


async def _find_target(svc: ReminderService, cid: str, rid: str | None, match: str | None) -> Reminder | None:
    if rid and (row := svc.store.get(rid)):
        return row
    return svc.store.find_match(cid, match or "") if match else None


async def _tool_update(
    reminder_id: str | None = None,
    text_match: str | None = None,
    due_iso: str | None = None,
    new_title: str | None = None,
    **_k: Any,
) -> str:
    svc, c = _svc(), _ctx()
    target = await _find_target(svc, c.chat_id, reminder_id, text_match)
    if target is None:
        return "TOOL_ERROR: No matching open reminder."
    due = resolve_due_time(user_text=c.user_turn_text, due_iso=due_iso, tz_name=default_user_timezone())
    if isinstance(due, str):
        return due.removeprefix("CLARIFY:").strip()
    updated = Reminder(
        id=target.id,
        source_message_id=target.source_message_id,
        chat_id=target.chat_id,
        text=(new_title or target.text).strip(),
        due_at_utc=due.due_at_utc.isoformat(),
        tz=default_user_timezone(),
        status="pending",
        created_at=target.created_at,
    )
    svc.unschedule(target.id)
    svc.store.upsert(updated)
    svc._schedule(updated)
    return f"Updated reminder for {due.display_local}: {updated.text}."


async def _tool_status(reminder_id: str | None, text_match: str | None, status: str, **_k: Any) -> str:
    svc, c = _svc(), _ctx()
    target = await _find_target(svc, c.chat_id, reminder_id, text_match)
    if target is None:
        return "TOOL_ERROR: No matching open reminder."
    svc.unschedule(target.id)
    svc.store.set_status(target.id, status)
    verb = "Canceled" if status == "canceled" else "Completed"
    return f"{verb} reminder: {target.text}."


async def _tool_cancel(reminder_id: str | None = None, text_match: str | None = None, **_k: Any) -> str:
    return await _tool_status(reminder_id, text_match, status="canceled")


async def _tool_complete(reminder_id: str | None = None, text_match: str | None = None, **_k: Any) -> str:
    return await _tool_status(reminder_id, text_match, status="completed")


class _Rt(Tool):
    def __init__(self, name: str, desc: str, params: dict, fn: Callable[..., Coroutine[Any, Any, str]]) -> None:
        self._n, self._d, self._p, self._fn = name, desc, params, fn

    @property
    def name(self) -> str:
        return self._n

    @property
    def description(self) -> str:
        return self._d

    @property
    def parameters(self) -> dict[str, Any]:
        return self._p

    async def execute(self, **kwargs: Any) -> ToolResult:
        if not nb_reminders_enabled():
            return ToolResult(_DISABLED)
        return ToolResult(await self._fn(**kwargs))


def reminder_tools() -> list[Tool]:
    m = {"type": "object", "properties": {"reminder_id": {"type": "string"}, "text_match": {"type": "string"}}, "required": []}
    return [
        _Rt("list_reminders", "List open reminders.", {"type": "object", "properties": {}, "required": []}, _tool_list),
        _Rt(
            "add_reminder",
            "Create a reminder.",
            {"type": "object", "properties": {"title": {"type": "string"}, "due_iso": {"type": "string"}}, "required": ["title"]},
            _tool_add,
        ),
        _Rt(
            "update_reminder",
            "Edit a reminder.",
            {"type": "object", "properties": {"reminder_id": {"type": "string"}, "text_match": {"type": "string"}, "due_iso": {"type": "string"}, "new_title": {"type": "string"}}, "required": []},
            _tool_update,
        ),
        _Rt("cancel_reminder", "Cancel a reminder.", m, _tool_cancel),
        _Rt("complete_reminder", "Complete a reminder.", m, _tool_complete),
    ]