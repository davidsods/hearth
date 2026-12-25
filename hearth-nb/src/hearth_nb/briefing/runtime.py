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
from math import ceil
from pathlib import Path
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import httpx
from nanobot.bus.delivery import ChannelNotReadyError
from nanobot.cron.service import CronJobSkippedError, CronService
from nanobot.cron.types import CronJob, CronJobState, CronPayload, CronSchedule
from telegram.error import NetworkError, RetryAfter

from hearth_nb.briefing.content import compose_briefing
from hearth_nb.channels.telegram_pairing import pairing_allows
from hearth_nb.store.db import get_hearth_db, lookup_hearth_handle, open_hearth_connection, resolve_hearth_db_path
from hearth_nb.reminders.runtime import SQLiteReminderStore, default_user_timezone
from hearth_nb.traces_cli import telegram_owner_chat_id

_BRIEFING_JOB_ID = "hearth-briefing"
_RETRY_JOB_ID = "hearth-briefing-retry"
_RETRY_PENDING = "retry:"  # retry:<date>|<timezone>[;<prior_claim_date>][@<deadline_ms>]
_LATE = timedelta(hours=2)
_PRIVATE_TELEGRAM_CHAT_ID = re.compile(r"[1-9][0-9]*")
_ACTIVE: BriefingService | None = None


def nb_briefing_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value("HEARTH_NB_BRIEFING_ENABLED")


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
    if last_fired_local_date and now_local.date().isoformat() <= last_fired_local_date:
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

    def claim_delivery(self, sched: BriefingSchedule, date_key: str) -> bool:
        """Persist the send attempt before delivery so a restart cannot replay it."""
        with self._lock, self._c:
            if self.get() != sched:
                return False
            return self._c.execute(
                "UPDATE briefing_schedule SET last_fired_local_date=? "
                "WHERE chat_id=? AND enabled=1 AND hour=? AND minute=? AND tz=? "
                "AND updated_at=? AND last_fired_local_date IS ?",
                (date_key, sched.chat_id, sched.hour, sched.minute, sched.tz,
                 sched.updated_at, sched.last_fired_local_date),
            ).rowcount == 1

    def release_delivery(self, chat_id: str, date_key: str, retry_key: str) -> bool:
        """Replace a live claim even if the owner edited the schedule during delivery."""
        with self._lock, self._c:
            return self._c.execute(
                "UPDATE briefing_schedule SET last_fired_local_date=? "
                "WHERE chat_id=? AND enabled=1 AND last_fired_local_date=?",
                (retry_key, chat_id, date_key),
            ).rowcount == 1

    def delete(self, chat_id: str) -> None:
        """The timer finds no schedule and skips."""
        with self._lock, self._c:
            self._c.execute("DELETE FROM briefing_schedule WHERE chat_id=?", (str(chat_id),))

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
        owner_chat_id: int | None = None,
        deliver: Callable[[str, str], Awaitable[None]] | None = None,
        now_ms: Callable[[], int] | None = None,
        reminder_store: SQLiteReminderStore | None = None,
    ) -> None:
        nb = data_dir / "nb"
        nb.mkdir(parents=True, exist_ok=True)
        self.data_dir = data_dir
        self._owner_chat_id = str(owner_chat_id) if owner_chat_id is not None else None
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
        if (state := sched.last_fired_local_date or "").startswith(_RETRY_PENDING):
            self._register_retry(sched.chat_id, state)

    def _register_retry(self, chat_id: str, retry_key: str) -> None:
        _, _, retry_at = retry_key.partition("@")
        schedule = CronSchedule(kind="at", at_ms=int(retry_at)) if retry_at else CronSchedule(kind="every", every_ms=60_000)
        job = CronJob(
            id=_RETRY_JOB_ID, name="Retry morning briefing", schedule=schedule,
            payload=CronPayload(kind="system_event", message=retry_key, origin_chat_id=chat_id),
        )
        if self._cron.register_system_job(job).state.next_run_at_ms is None:  # Wake on the next tick if already due.
            job.schedule = CronSchedule(kind="every", every_ms=1)
            self._cron.register_system_job(job)

    async def configure(self, *, chat_id: str, hour: int, minute: int, tz: str | None = None) -> str:
        if not _PRIVATE_TELEGRAM_CHAT_ID.fullmatch(str(chat_id)):
            return "Set up your morning briefing in a private chat with Hearth."
        if str(chat_id) != self._owner_chat_id:
            return "Only the Hearth owner can set up the morning briefing."
        tz_name = (tz or default_user_timezone()).strip()
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        prev = self.store.get()
        last_fired = prev.last_fired_local_date if prev and prev.chat_id == str(chat_id) else None
        if prev and last_fired and last_fired.startswith(_RETRY_PENDING):
            state, sep, deadline = last_fired.partition("@")
            if not prev.enabled:
                last_fired = state.partition(";")[2] or None
            elif "|" not in state:  # Preserve the timezone of an older retry key.
                last_fired = f"{state}|{prev.tz}{sep}{deadline}"
        sched = BriefingSchedule(str(chat_id), hour, minute, tz_name, True, last_fired, now)
        self.store.upsert(sched)
        if not (last_fired or "").startswith(_RETRY_PENDING):
            self._cron.remove_system_job(_RETRY_JOB_ID)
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
        self._cron.remove_system_job(_RETRY_JOB_ID)
        return "Morning briefing stopped."

    async def _on_job(self, job: CronJob) -> None:
        if job.id not in {_BRIEFING_JOB_ID, _RETRY_JOB_ID}:
            raise CronJobSkippedError("skip")
        try:
            await self._send_due(job)
        except ChannelNotReadyError:
            raise CronJobSkippedError("delivery_not_ready") from None
        finally:
            if job.id == _RETRY_JOB_ID and self._cron.get_job(job.id) is job:
                self._cron.remove_system_job(_RETRY_JOB_ID)

    async def _send_due(self, job: CronJob) -> None:
        sched = self.store.get()
        if sched is None or not sched.enabled:
            raise CronJobSkippedError("off")
        if not _PRIVATE_TELEGRAM_CHAT_ID.fullmatch(sched.chat_id):
            raise CronJobSkippedError("not_private")
        if sched.chat_id != self._owner_chat_id:
            raise CronJobSkippedError("not_owner")
        now_ms = self._now_ms()
        local = datetime.fromtimestamp(now_ms / 1000, tz=ZoneInfo(sched.tz))
        state, _, retry_at = (sched.last_fired_local_date or "").partition("@")
        deadline_ms = int(retry_at) if retry_at else None
        retry_state, _, prior_claim = state.partition(";")
        pending = retry_state.startswith(_RETRY_PENDING)
        last_fired = prior_claim if pending else state
        if pending and deadline_ms is not None and now_ms < deadline_ms:
            if job.id == _RETRY_JOB_ID or self._cron.get_job(_RETRY_JOB_ID) is None:
                self._register_retry(sched.chat_id, f"{state}@{retry_at}")
            raise ChannelNotReadyError("Telegram retry delay has not elapsed")
        retry_day, _, retry_tz = retry_state.removeprefix(_RETRY_PENDING).partition("|")
        retry_ms = deadline_ms if deadline_ms is not None and now_ms - deadline_ms <= 1_000 else now_ms
        retry_local = datetime.fromtimestamp(retry_ms / 1000, ZoneInfo(retry_tz or sched.tz)) if pending else local
        retry_due = pending and retry_day == retry_local.date().isoformat()
        retry_matches = (job.payload.origin_chat_id, job.payload.message) == (sched.chat_id, sched.last_fired_local_date)
        if job.id == _RETRY_JOB_ID and not (retry_due and retry_matches):
            raise CronJobSkippedError("retry_expired")
        if job.id == _BRIEFING_JOB_ID and (retry_due or _should_skip_fire(
            tz_name=sched.tz,
            hour=sched.hour,
            minute=sched.minute,
            now_ms=now_ms,
            last_fired_local_date=last_fired,
        )):
            raise CronJobSkippedError("late_or_done")
        if self._deliver is None:
            raise CronJobSkippedError("no_delivery")
        body = await compose_briefing(
            data_dir=self.data_dir, chat_id=sched.chat_id, local=retry_local if retry_due else local,
            reminder_store=self._reminder_store,
        )
        from hearth_nb.nudges import for_briefing  # HEA-497; empty when its flag is off

        nudge, nudged = for_briefing(self.data_dir, sched.chat_id)
        claim_day = retry_day if retry_due else local.date().isoformat()
        if not self.store.claim_delivery(sched, claim_day):
            raise CronJobSkippedError("schedule_changed_or_done")
        try:
            await self._deliver(sched.chat_id, body + nudge)
            nudged()
        except (ChannelNotReadyError, NetworkError, RetryAfter) as exc:
            if isinstance(exc, NetworkError) and not isinstance(
                exc.__cause__, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout),
            ):
                raise
            retry_key = f"{_RETRY_PENDING}{claim_day}|{retry_local.tzinfo if retry_due else sched.tz}"
            retry_key += f";{last_fired}" if last_fired else ""
            if isinstance(exc, RetryAfter):
                delay = exc.retry_after
                seconds = delay.total_seconds() if isinstance(delay, timedelta) else delay
                retry_key += f"@{self._now_ms() + ceil(seconds * 1_000)}"
            if self.store.release_delivery(sched.chat_id, claim_day, retry_key):
                self._register_retry(sched.chat_id, retry_key)
            raise ChannelNotReadyError("Briefing was not submitted") from None


async def send_telegram_briefing(channel: Any, chat_id: str, body: str) -> None:
    app = await channel._wait_for_app()
    if app is None or not pairing_allows(channel, chat_id):
        raise ChannelNotReadyError("Telegram bot not running")
    # A timeout may mean Telegram already accepted the briefing.
    await app.bot.send_message(chat_id=int(chat_id), text=body)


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
        _ACTIVE = BriefingService(settings.data_dir, owner_chat_id=telegram_owner_chat_id(settings), reminder_store=store)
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
