"""APScheduler-backed reminder delivery (in-memory jobs; hearth.db is source of truth)."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Callable, Literal, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

logger = logging.getLogger(__name__)

ReminderStatus = Literal["pending", "fired", "completed", "canceled", "snoozed"]

# Fire at most once within 7 days after the due time (sleep / downtime).
DEFAULT_MISFIRE_GRACE_SECONDS = 7 * 24 * 60 * 60
FIRE_TOLERANCE_SECONDS = 30


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _utc_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


@dataclass(frozen=True, slots=True)
class Reminder:
    """Minimal reminder row shape (matches HEA-48 ``reminders`` table)."""

    id: str
    source_message_id: str | None
    chat_id: str
    text: str
    due_at_utc: str
    tz: str
    recurrence: str | None
    status: ReminderStatus
    created_at: str
    fired_at: str | None = None
    snoozed_until: str | None = None
    eventkit_id: str | None = None

    def effective_due_utc(self) -> datetime:
        """Due instant, honoring an active snooze."""
        if self.status == "snoozed" and self.snoozed_until:
            return _parse_utc_iso(self.snoozed_until)
        return _parse_utc_iso(self.due_at_utc)


def _parse_utc_iso(value: str) -> datetime:
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0)


@runtime_checkable
class ReminderStore(Protocol):
    def list_due(self, now_utc: datetime) -> list[Reminder]: ...

    def list_pending(self) -> list[Reminder]: ...

    def mark_fired(self, reminder_id: str, fired_at: str) -> bool: ...

    def snooze(self, reminder_id: str, until_utc: str) -> None: ...

    def complete(self, reminder_id: str) -> None: ...

    def get(self, reminder_id: str) -> Reminder | None: ...


@runtime_checkable
class Sender(Protocol):
    async def send(self, chat_id: str, text: str) -> int | str: ...


@runtime_checkable
class ThreadMemory(Protocol):
    def append_message(self, chat_id: str, role: Literal["assistant"], content: str) -> object: ...


@runtime_checkable
class ChatAllowlist(Protocol):
    def is_allowed(self, chat_id: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class QuietHours:
    """Local wall-clock window when proactive reminders are deferred."""

    start: time
    end: time
    tz: ZoneInfo
    ignored: bool = False

    def defer_until(self, instant_utc: datetime) -> datetime | None:
        if self.ignored:
            return None
        local = instant_utc.astimezone(self.tz)
        local_t = local.timetz().replace(tzinfo=None)
        if self._in_window(local_t):
            # After quiet period ends today or tomorrow.
            if self.start <= self.end:
                end_local = local.replace(
                    hour=self.end.hour,
                    minute=self.end.minute,
                    second=self.end.second,
                    microsecond=0,
                )
                if local_t < self.end:
                    return end_local.astimezone(timezone.utc)
                next_day = local.date() + timedelta(days=1)
                end_local = datetime.combine(next_day, self.end, tzinfo=self.tz)
                return end_local.astimezone(timezone.utc)
            # Overnight window (e.g. 22:00–07:00)
            if local_t >= self.start:
                next_day = local.date() + timedelta(days=1)
                end_local = datetime.combine(next_day, self.end, tzinfo=self.tz)
            else:
                end_local = local.replace(
                    hour=self.end.hour,
                    minute=self.end.minute,
                    second=self.end.second,
                    microsecond=0,
                )
            return end_local.astimezone(timezone.utc)
        return None

    def _in_window(self, local_t: time) -> bool:
        if self.start <= self.end:
            return self.start <= local_t < self.end
        return local_t >= self.start or local_t < self.end


class RecurrenceError(ValueError):
    """Recurrence string cannot be scheduled."""


_WEEKDAY_MAP = {
    "mon": 0,
    "monday": 0,
    "tue": 1,
    "tuesday": 1,
    "wed": 2,
    "wednesday": 2,
    "thu": 3,
    "thursday": 3,
    "fri": 4,
    "friday": 4,
    "sat": 5,
    "saturday": 5,
    "sun": 6,
    "sunday": 6,
}


def parse_recurrence(recurrence: str, tz_name: str) -> CronTrigger:
    """
  Parse supported recurrence phrases into an APScheduler cron trigger.

  Supports ``weekly:monday:09:00`` and natural phrases like ``every Monday at 9``.
  """
    cleaned = recurrence.strip().lower()
    tz = ZoneInfo(tz_name) if tz_name else ZoneInfo("UTC")

    if cleaned.startswith("weekly:"):
        _, day, hhmm = cleaned.split(":", 2)
        hour_s, minute_s = (hhmm.split(":", 1) + ["0"])[:2]
        dow = _WEEKDAY_MAP.get(day.strip(), None)
        if dow is None:
            raise RecurrenceError(f"Unsupported weekday in recurrence: {recurrence!r}")
        return CronTrigger(
            day_of_week=dow,
            hour=int(hour_s),
            minute=int(minute_s),
            timezone=tz,
        )

    match = re.match(
        r"every\s+(monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
        r"\s+at\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?",
        cleaned,
    )
    if match:
        day_name, hour_s, minute_s, ampm = match.groups()
        hour = int(hour_s)
        minute = int(minute_s or 0)
        if ampm == "pm" and hour < 12:
            hour += 12
        if ampm == "am" and hour == 12:
            hour = 0
        dow = _WEEKDAY_MAP[day_name]
        return CronTrigger(day_of_week=dow, hour=hour, minute=minute, timezone=tz)

    raise RecurrenceError(f"Unsupported recurrence pattern: {recurrence!r}")


def format_reminder_message(reminder: Reminder, *, late: bool) -> str:
    due_local = _parse_utc_iso(reminder.due_at_utc).astimezone(
        ZoneInfo(reminder.tz) if reminder.tz else timezone.utc
    )
    due_label = due_local.strftime("%Y-%m-%d %H:%M %Z")
    prefix = f"Reminder (was due {due_label}): " if late else "Reminder: "
    body = f"{prefix}{reminder.text}\n\nReply done to complete or snooze 10m to snooze."
    return body


def parse_snooze_reply(text: str, *, now_utc: datetime | None = None) -> timedelta | None:
    """Parse snooze duration from a reply (``snooze``, ``snooze 30m``, ``snooze 1 hour``)."""
    now = now_utc or utc_now()
    lowered = text.strip().lower()
    if lowered in {"snooze", "snooze.", "later"}:
        return timedelta(minutes=10)
    match = re.match(r"^snooze\s+(\d+)\s*(m|min|mins|minutes|h|hr|hrs|hour|hours)?$", lowered)
    if match:
        amount = int(match.group(1))
        unit = match.group(2) or "m"
        if unit.startswith("h"):
            return timedelta(hours=amount)
        return timedelta(minutes=amount)
    if lowered.startswith("snooze "):
        import dateparser

        parsed = dateparser.parse(
            lowered.removeprefix("snooze ").strip(),
            settings={
                "RETURN_AS_TIMEZONE_AWARE": True,
                "RELATIVE_BASE": now.replace(tzinfo=None),
            },
        )
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            target = parsed.astimezone(timezone.utc).replace(microsecond=0)
            if target > now:
                return target - now
    return None


def parse_complete_reply(text: str) -> bool:
    lowered = text.strip().lower()
    return lowered in {"done", "complete", "completed", "ok", "got it", "mark done"}


def unsupported_recurrence_message(recurrence: str) -> str:
    return (
        "I can't schedule that recurring reminder yet "
        f"({recurrence!r}). Try a single due time, or use "
        "'every Monday at 9' / weekly:monday:09:00."
    )


@dataclass
class ReminderScheduler:
    store: ReminderStore
    sender: Sender
    memory: ThreadMemory
    allowlist: ChatAllowlist
    quiet_hours: QuietHours | None = None
    misfire_grace_seconds: int = DEFAULT_MISFIRE_GRACE_SECONDS
    now_fn: Callable[[], datetime] = utc_now
    _scheduler: AsyncIOScheduler | None = None
    _fired_job_guard: asyncio.Lock | None = None
    _last_fired_by_chat: dict[str, str] | None = None

    def __post_init__(self) -> None:
        self._fired_job_guard = asyncio.Lock()
        self._last_fired_by_chat = {}

    def _job_id(self, reminder_id: str) -> str:
        return f"hearth-reminder-{reminder_id}"

    async def start(self) -> None:
        if self._scheduler is not None:
            return
        self._scheduler = AsyncIOScheduler(
            job_defaults={
                "coalesce": True,
                "max_instances": 1,
                "misfire_grace_time": self.misfire_grace_seconds,
            }
        )
        self._scheduler.start()
        await self.rebuild_jobs(fire_overdue=True)

    async def shutdown(self) -> None:
        if self._scheduler is None:
            return
        self._scheduler.shutdown(wait=False)
        self._scheduler = None

    async def rebuild_jobs(self, *, fire_overdue: bool = False) -> None:
        """Re-register in-memory APScheduler jobs from pending reminder rows."""
        assert self._scheduler is not None
        now = self.now_fn()
        if fire_overdue:
            for reminder in self.store.list_due(now):
                if reminder.status not in ("pending", "snoozed"):
                    continue
                await self._fire_reminder(reminder.id, expected_misfire=True)

        for job in self._scheduler.get_jobs():
            if job.id.startswith("hearth-reminder-"):
                job.remove()

        for reminder in self.store.list_pending():
            if reminder.recurrence:
                try:
                    trigger = parse_recurrence(reminder.recurrence, reminder.tz or "UTC")
                except RecurrenceError:
                    self._schedule_one_shot(reminder, reminder.effective_due_utc())
                    continue
                self._scheduler.add_job(
                    self._fire_reminder,
                    trigger=trigger,
                    args=[reminder.id, False],
                    id=self._job_id(reminder.id),
                    replace_existing=True,
                )
                continue

            run_at = reminder.effective_due_utc()
            self._schedule_one_shot(reminder, run_at)

    def _schedule_one_shot(self, reminder: Reminder, run_at: datetime) -> None:
        assert self._scheduler is not None
        if run_at.tzinfo is None:
            run_at = run_at.replace(tzinfo=timezone.utc)
        defer = None
        if self.quiet_hours is not None:
            defer = self.quiet_hours.defer_until(run_at)
        if defer is not None and defer > run_at:
            run_at = defer
        self._scheduler.add_job(
            self._fire_reminder,
            trigger=DateTrigger(run_date=run_at),
            args=[reminder.id, False],
            id=self._job_id(reminder.id),
            replace_existing=True,
        )

    async def _fire_reminder(
        self,
        reminder_id: str,
        expected_misfire: bool = False,
        **_kwargs: object,
    ) -> None:
        assert self._fired_job_guard is not None
        async with self._fired_job_guard:
            reminder = self.store.get(reminder_id)
            if reminder is None:
                return
            if reminder.status not in ("pending", "snoozed"):
                return
            if not self.allowlist.is_allowed(reminder.chat_id):
                logger.warning(
                    "Skipping reminder id=%s — chat not on allowlist", reminder_id
                )
                return

            now = self.now_fn()
            if self.quiet_hours is not None:
                defer = self.quiet_hours.defer_until(now)
                if defer is not None and defer > now:
                    self._reschedule_snooze(reminder_id, defer)
                    return

            due = reminder.effective_due_utc()
            late = expected_misfire or (now - due) > timedelta(
                seconds=FIRE_TOLERANCE_SECONDS
            )

            if reminder.recurrence:
                try:
                    parse_recurrence(reminder.recurrence, reminder.tz or "UTC")
                except RecurrenceError:
                    text = unsupported_recurrence_message(reminder.recurrence or "")
                    await self._deliver(reminder, text)
                    self.store.complete(reminder_id)
                    return

            body = format_reminder_message(reminder, late=late)
            await self._deliver(reminder, body)
            marked = self.store.mark_fired(reminder_id, _utc_iso(now))
            if not marked:
                return
            assert self._last_fired_by_chat is not None
            self._last_fired_by_chat[reminder.chat_id] = reminder_id
            if not reminder.recurrence:
                assert self._scheduler is not None
                job = self._scheduler.get_job(self._job_id(reminder_id))
                if job is not None:
                    job.remove()

    async def _deliver(self, reminder: Reminder, text: str) -> None:
        if not self.allowlist.is_allowed(reminder.chat_id):
            return
        await self.sender.send(reminder.chat_id, text)
        self.memory.append_message(reminder.chat_id, "assistant", text)

    def _reschedule_snooze(self, reminder_id: str, run_at: datetime) -> None:
        assert self._scheduler is not None
        self._scheduler.add_job(
            self._fire_reminder,
            trigger=DateTrigger(run_date=run_at),
            args=[reminder_id, False],
            id=self._job_id(reminder_id),
            replace_existing=True,
        )

    async def handle_reply(self, chat_id: str, text: str) -> bool:
        """
        Handle snooze/complete replies for the most recently fired reminder in ``chat_id``.

        Returns True when the text was consumed as a reminder action.
        """
        if parse_complete_reply(text):
            return self._complete_latest_fired(chat_id)
        delta = parse_snooze_reply(text, now_utc=self.now_fn())
        if delta is None:
            return False
        return await self._snooze_latest_fired(chat_id, delta)

    def _complete_latest_fired(self, chat_id: str) -> bool:
        rid = self._latest_fired_id(chat_id)
        if rid is None:
            return False
        reminder = self.store.get(rid)
        if reminder is None or reminder.status != "fired":
            return False
        self.store.complete(rid)
        assert self._scheduler is not None
        job = self._scheduler.get_job(self._job_id(rid))
        if job is not None:
            job.remove()
        return True

    async def _snooze_latest_fired(self, chat_id: str, delta: timedelta) -> bool:
        rid = self._latest_fired_id(chat_id)
        if rid is None:
            return False
        reminder = self.store.get(rid)
        if reminder is None or reminder.status != "fired":
            return False
        until = self.now_fn() + delta
        self.store.snooze(rid, _utc_iso(until))
        assert self._scheduler is not None
        self._reschedule_snooze(rid, until)
        ack = (
            f"Snoozed until "
            f"{until.astimezone(ZoneInfo(reminder.tz or 'UTC')).strftime('%Y-%m-%d %H:%M %Z')}."
        )
        await self._deliver(reminder, ack)
        return True

    def _latest_fired_id(self, chat_id: str) -> str | None:
        assert self._last_fired_by_chat is not None
        return self._last_fired_by_chat.get(chat_id)


class SettingsTelegramAllowlist:
    """Wrap ``Settings`` Telegram allowlist for numeric chat ids."""

    def __init__(
        self,
        *,
        allowed_chat_ids: list[int],
        allow_unrestricted: bool,
    ) -> None:
        self._allowed = set(allowed_chat_ids)
        self._allow_unrestricted = allow_unrestricted

    def is_allowed(self, chat_id: str) -> bool:
        try:
            numeric = int(chat_id)
        except ValueError:
            return False
        if self._allowed:
            return numeric in self._allowed
        return self._allow_unrestricted


def quiet_hours_from_preferences(
    *,
    start: str | None,
    end: str | None,
    tz_name: str | None,
    ignore_quiet: bool,
) -> QuietHours | None:
    if not start or not end:
        return None
    try:
        sh, sm = [int(x) for x in start.split(":")[:2]]
        eh, em = [int(x) for x in end.split(":")[:2]]
    except ValueError:
        return None
    tz = ZoneInfo(tz_name or "UTC")
    return QuietHours(
        start=time(sh, sm),
        end=time(eh, em),
        tz=tz,
        ignored=ignore_quiet,
    )