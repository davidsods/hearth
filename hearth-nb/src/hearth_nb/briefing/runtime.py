"""HEA-50: SQLite briefing schedule + nanobot CronService (MIT croniter via nanobot)."""

from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from nanobot.cron.service import CronJobSkippedError, CronService
from nanobot.cron.types import CronJob, CronJobState, CronPayload, CronSchedule

from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.store.db import get_hearth_db, lookup_hearth_handle, open_hearth_connection, resolve_hearth_db_path
from hearth_nb.reminders.runtime import Reminder, SQLiteReminderStore, default_user_timezone
from hearth_nb.reply_sanitize import sanitize_assistant_reply

_BRIEFING_JOB_ID = "hearth-briefing"
_LATE = timedelta(hours=2)
_ACTIVE: BriefingService | None = None


def nb_briefing_enabled() -> bool:
    v = (os.environ.get("HEARTH_NB_BRIEFING_ENABLED") or "").strip().lower()
    return v in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class BriefingSchedule:
    chat_id: str
    hour: int
    minute: int
    tz: str
    enabled: bool
    last_fired_local_date: str | None
    updated_at: str


@dataclass(frozen=True)
class BriefingTurnContext:
    chat_id: str
    user_turn_text: str


_TURN: ContextVar[BriefingTurnContext | None] = ContextVar("nb_brief_turn", default=None)


def set_briefing_turn_context(ctx: BriefingTurnContext | None) -> None:
    _TURN.set(ctx)


def get_briefing_turn_context() -> BriefingTurnContext | None:
    return _TURN.get()


def _reminders_due_today(store: SQLiteReminderStore, tz_name: str, ref: datetime) -> list[Reminder]:
    tz = ZoneInfo(tz_name)
    today = ref.astimezone(tz).date()
    start = datetime.combine(today, dt_time.min, tzinfo=tz).astimezone(timezone.utc)
    end = start + timedelta(days=1)
    out: list[Reminder] = []
    for row in store.list_pending():
        due = datetime.fromisoformat(row.due_at_utc.replace("Z", "+00:00"))
        if due.tzinfo is None:
            due = due.replace(tzinfo=timezone.utc)
        if start <= due < end:
            out.append(row)
    return out


def _compose_briefing(
    *,
    tz_name: str,
    reference_utc: datetime,
    reminder_store: SQLiteReminderStore | None,
) -> str:
    local = reference_utc.astimezone(ZoneInfo(tz_name))
    lines = [f"Morning briefing — {local.strftime('%a %b %d, %Y')}"]
    if reminder_store is not None:
        due = _reminders_due_today(reminder_store, tz_name, reference_utc)
        if due:
            lines.extend(["", "Reminders today:"])
            lines.extend(f"- {sanitize_document_text(r.text) or '[item]'}" for r in due)
    return sanitize_assistant_reply("\n".join(lines))


def _should_skip_fire(
    *,
    tz_name: str,
    hour: int,
    minute: int,
    now_ms: int,
    last_fired_local_date: str | None,
) -> bool:
    tz = ZoneInfo(tz_name)
    now_local = datetime.fromtimestamp(now_ms / 1000, tz=tz)
    if last_fired_local_date == now_local.date().isoformat():
        return True
    sched = datetime.combine(now_local.date(), dt_time(hour=hour, minute=minute), tzinfo=tz)
    return now_ms > int(sched.timestamp() * 1000) + int(_LATE.total_seconds() * 1000)


class SQLiteBriefingStore:
    def __init__(self, path: Path) -> None:
        self.path = path.expanduser()
        shared = lookup_hearth_handle(self.path)
        if shared is not None:
            self._lock = shared.lock
            self._c = shared.conn
            self._shared = True
        else:
            self._c = open_hearth_connection(self.path)
            self._lock = threading.RLock()
            self._shared = False

    def close(self) -> None:
        if not self._shared:
            self._c.close()

    def get(self) -> BriefingSchedule | None:
        with self._lock:
            row = self._c.execute(
                "SELECT * FROM briefing_schedule ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        return BriefingSchedule(
            chat_id=row["chat_id"],
            hour=int(row["hour"]),
            minute=int(row["minute"]),
            tz=row["tz"],
            enabled=bool(row["enabled"]),
            last_fired_local_date=row["last_fired_local_date"],
            updated_at=row["updated_at"],
        )

    def upsert(self, sched: BriefingSchedule) -> BriefingSchedule:
        with self._lock:
            self._c.execute(
                "INSERT INTO briefing_schedule VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(chat_id) DO UPDATE SET hour=excluded.hour, minute=excluded.minute,"
                " tz=excluded.tz, enabled=excluded.enabled,"
                " last_fired_local_date=excluded.last_fired_local_date, updated_at=excluded.updated_at",
                (
                    sched.chat_id,
                    sched.hour,
                    sched.minute,
                    sched.tz,
                    int(sched.enabled),
                    sched.last_fired_local_date,
                    sched.updated_at,
                ),
            )
            self._c.commit()
        return self.get() or sched

    def mark_fired_today(self, date_key: str) -> None:
        row = self.get()
        if row is None:
            return
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        self.upsert(
            BriefingSchedule(
                chat_id=row.chat_id,
                hour=row.hour,
                minute=row.minute,
                tz=row.tz,
                enabled=row.enabled,
                last_fired_local_date=date_key,
                updated_at=now,
            )
        )

    def disable(self, chat_id: str) -> None:
        row = self.get()
        if row is None or row.chat_id != str(chat_id):
            return
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        self.upsert(
            BriefingSchedule(
                chat_id=row.chat_id,
                hour=row.hour,
                minute=row.minute,
                tz=row.tz,
                enabled=False,
                last_fired_local_date=row.last_fired_local_date,
                updated_at=now,
            )
        )


class BriefingService:
    def __init__(
        self,
        data_dir: Path,
        *,
        deliver: Callable[[str, str], Awaitable[None]] | None = None,
        now_ms: Callable[[], int] | None = None,
        reminder_store: SQLiteReminderStore | None = None,
    ) -> None:
        nb = data_dir / "nb"
        nb.mkdir(parents=True, exist_ok=True)
        self.data_dir = data_dir
        get_hearth_db(data_dir)
        self.store = SQLiteBriefingStore(resolve_hearth_db_path(data_dir))
        self._reminders = reminder_store
        self._cron = CronService(nb / "cron" / "briefing_jobs.json", on_job=self._on_job)
        self._deliver = deliver
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))
        self._started = False

    def _reminder_store(self) -> SQLiteReminderStore | None:
        if self._reminders is not None:
            return self._reminders
        hearth = resolve_hearth_db_path(self.data_dir)
        return SQLiteReminderStore(hearth) if hearth.is_file() else None

    async def start(self) -> None:
        if self._started:
            return
        await self._cron.start()
        if (sched := self.store.get()) and sched.enabled:
            self._register_cron(sched)
        self._started = True

    async def stop(self) -> None:
        if self._started:
            self._cron.stop()
            self.store.close()
            self._started = False

    def _register_cron(self, sched: BriefingSchedule) -> None:
        now = self._now_ms()
        self._cron.register_system_job(
            CronJob(
                id=_BRIEFING_JOB_ID,
                name="hearth-daily-briefing",
                schedule=CronSchedule(
                    kind="cron",
                    expr=f"{sched.minute} {sched.hour} * * *",
                    tz=sched.tz,
                ),
                payload=CronPayload(
                    kind="system_event",
                    message="briefing",
                    origin_chat_id=sched.chat_id,
                ),
                state=CronJobState(next_run_at_ms=now),
                created_at_ms=now,
                updated_at_ms=now,
            )
        )

    async def configure(self, *, chat_id: str, hour: int, minute: int, tz: str | None = None) -> str:
        tz_name = (tz or default_user_timezone()).strip()
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        sched = BriefingSchedule(str(chat_id), hour, minute, tz_name, True, None, now)
        self.store.upsert(sched)
        self._register_cron(sched)
        label = datetime.now(ZoneInfo(tz_name)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        return f"I'll send your morning briefing around {label.strftime('%I:%M %p').lstrip('0')} ({tz_name}) in this chat."

    async def stop_schedule(self, *, chat_id: str) -> str:
        prev = self.store.get()
        if prev is None or not prev.enabled:
            return "You don't have a morning briefing scheduled."
        if prev.chat_id != str(chat_id):
            return "Only the chat that set the briefing can stop it."
        self.store.disable(chat_id)
        self._cron.enable_job(_BRIEFING_JOB_ID, False)
        return "Morning briefing stopped."

    async def _on_job(self, job: CronJob) -> None:
        if job.id != _BRIEFING_JOB_ID:
            raise CronJobSkippedError("skip")
        sched = self.store.get()
        if sched is None or not sched.enabled:
            raise CronJobSkippedError("off")
        now_ms = self._now_ms()
        tz = ZoneInfo(sched.tz)
        today_key = datetime.fromtimestamp(now_ms / 1000, tz=tz).date().isoformat()
        if _should_skip_fire(
            tz_name=sched.tz,
            hour=sched.hour,
            minute=sched.minute,
            now_ms=now_ms,
            last_fired_local_date=sched.last_fired_local_date,
        ):
            self.store.mark_fired_today(today_key)
            raise CronJobSkippedError("late_or_done")
        body = _compose_briefing(
            tz_name=sched.tz,
            reference_utc=datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc),
            reminder_store=self._reminder_store(),
        )
        if self._deliver:
            await self._deliver(sched.chat_id, body)
        self.store.mark_fired_today(today_key)


async def stop_briefing_cron() -> None:
    global _ACTIVE
    if _ACTIVE is not None:
        await _ACTIVE.stop()
        _ACTIVE = None


def get_briefing_service(settings: Any, *, reminder_service: Any | None = None) -> BriefingService | None:
    global _ACTIVE
    if not nb_briefing_enabled():
        return None
    if _ACTIVE is None:
        store = reminder_service.store if reminder_service is not None else None
        _ACTIVE = BriefingService(settings.data_dir, reminder_store=store)
    return _ACTIVE


def reset_briefing_service_for_tests() -> None:
    global _ACTIVE
    _ACTIVE = None


BRIEFING_TOOL_NAMES = frozenset({"configure_daily_briefing", "stop_daily_briefing"})
_TIME = (
    re.compile(r"\b(\d{1,2}):(\d{2})\s*(am|pm)?\b", re.I),
    re.compile(r"\bat\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", re.I),
    re.compile(r"\bto\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", re.I),
)


def user_message_requests_briefing_action(text: str) -> bool:
    low = text.lower()
    return "briefing" in low and any(
        t in low for t in ("send", "every", "morning", "daily", "stop", "move", "cancel", "turn off", "disable", "at ", " to ")
    )


def briefing_tool_allowlist(user_text: str) -> frozenset[str]:
    low = user_text.lower()
    if "briefing" in low and any(w in low for w in ("stop", "cancel", "turn off", "disable")):
        return frozenset({"stop_daily_briefing"})
    return frozenset({"configure_daily_briefing"})


def parse_briefing_local_time(user_text: str) -> tuple[int, int] | None:
    for i, pattern in enumerate(_TIME):
        m = pattern.search(user_text)
        if not m:
            continue
        hour, minute = int(m.group(1)), int(m.group(2) or 0)
        mer = (m.group(3) or ("am" if i == 2 and hour <= 12 else None))
        if mer:
            ml = mer.lower()
            if ml == "pm" and hour < 12:
                hour += 12
            if ml == "am" and hour == 12:
                hour = 0
        return hour % 24, minute
    return None