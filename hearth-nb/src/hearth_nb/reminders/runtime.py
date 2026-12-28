"""HEA-146: SQLite reminders + nanobot cron."""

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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal
from zoneinfo import ZoneInfo

from hearth_nb import important_dates
from hearth_nb import follow_through
from hearth_nb.flags import goals_enabled
from hearth_nb.goals import ensure_goal_cron, stop_goal_cron
from hearth_nb.store.db import get_hearth_db, lookup_hearth_handle, open_hearth_connection, resolve_hearth_db_path
from nanobot.cron.service import CronJobSkippedError, CronService
from nanobot.cron.types import CronJob, CronJobState, CronPayload, CronSchedule

ReminderStatus = Literal["pending", "fired", "completed", "canceled"]
_ACTIVE: ReminderService | None = None
_LOG = logging.getLogger(__name__)


def nb_reminders_enabled() -> bool:
    """Default off; set HEARTH_NB_REMINDERS_ENABLED=1 to expose reminder tools."""
    from hearth_nb.flags import flag_env_value

    return flag_env_value("HEARTH_NB_REMINDERS_ENABLED")


def default_user_timezone() -> str:
    from hearth_nb.settings import get_settings

    tz = get_settings().user_timezone.strip()
    return tz or "America/Los_Angeles"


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
    list_item_id: int | None = None


@dataclass(frozen=True)
class ParsedDue:
    due_at_utc: datetime
    display_local: str


@dataclass(frozen=True)
class ReminderTurnContext:
    chat_id: str
    user_turn_text: str
    untrusted_document_text: str | None = None
    source_message_id: str | None = None


_TURN: ContextVar[ReminderTurnContext | None] = ContextVar("nb_rem_turn", default=None)
_TURN_SOURCE_ANCHOR: ContextVar[str | None] = ContextVar("nb_rem_source_anchor", default=None)


def reset_reminder_turn_source_anchor() -> None:
    _TURN_SOURCE_ANCHOR.set(None)


def resolve_reminder_source_message_id(explicit: str | None) -> str:
    """One synthetic nb-turn id per async turn when Telegram does not supply a message id."""
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip()
    anchored = _TURN_SOURCE_ANCHOR.get()
    if anchored:
        return anchored
    new_id = f"nb-turn:{uuid.uuid4()}"
    _TURN_SOURCE_ANCHOR.set(new_id)
    return new_id


def set_reminder_turn_context(ctx: ReminderTurnContext | None) -> None:
    _TURN.set(ctx)
    if ctx is None:
        _TURN_SOURCE_ANCHOR.set(None)


def get_reminder_turn_context() -> ReminderTurnContext | None:
    return _TURN.get()


def resolve_due_time(
    *, user_text: str, due_iso: str | None, tz_name: str, reference_utc: datetime | None = None
) -> ParsedDue | str:
    from hearth_nb.reminders.when import due_from_text, plain_time

    tz = ZoneInfo(tz_name)
    if due_iso:
        try:
            dt = datetime.fromisoformat(due_iso.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=tz)
            return ParsedDue(dt.astimezone(timezone.utc), plain_time(dt.astimezone(tz)))
        except ValueError:
            pass
    due = due_from_text(user_text, (reference_utc or datetime.now(timezone.utc)).astimezone(tz))
    if isinstance(due, str):
        return f"CLARIFY: {due}"
    return ParsedDue(due.astimezone(timezone.utc), plain_time(due))


def resolve_request_due_time(
    *, user_text: str, due_iso: str | None, tz_name: str, repeats: bool = False
) -> ParsedDue | str:
    """Due time for a reminder tool call: the user's words first, then the model's time if it can be right."""
    from hearth_nb.reminders.when import due_for_request, plain_time

    due = due_for_request(user_text, due_iso, datetime.now(ZoneInfo(tz_name)), repeats=repeats)
    return due if isinstance(due, str) else ParsedDue(due.astimezone(timezone.utc), plain_time(due))


def format_reminder_list(items: list[Reminder], repeats: dict[str, str] | None = None) -> str:
    if not items:
        return "No open reminders."
    known = repeats or {}
    lines = [
        f"- {r.text} (id={r.id[:8]})" + (f" [repeats {known[r.id]}]" if r.id in known else "")
        for r in items
    ]
    return f"{len(items)} reminder(s):\n" + "\n".join(lines)


class SQLiteReminderStore:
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

    def _one(self, row: sqlite3.Row | None) -> Reminder | None:
        return Reminder(**dict(row)) if row else None

    def get_by_source_message(self, sid: str) -> Reminder | None:
        with self._lock:
            return self._one(
                self._c.execute("SELECT * FROM reminders WHERE source_message_id=?", (sid,)).fetchone()
            )

    def list_for_chat(self, chat_id: str) -> list[Reminder]:
        with self._lock:
            rows = self._c.execute(
                "SELECT * FROM reminders WHERE chat_id=? AND status='pending' AND list_item_id IS NULL ORDER BY due_at_utc",
                (str(chat_id),),
            ).fetchall()
        return [self._one(r) for r in rows if r]

    def find_match(self, chat_id: str, needle: str) -> Reminder | None:
        with self._lock:
            row = self._c.execute(
                "SELECT * FROM reminders WHERE chat_id=? AND status='pending' AND list_item_id IS NULL AND text LIKE ? "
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

    # HEA-433: recurring series live in reminder_recurrence (one row per series).
    def set_recurrence(self, rid: str, rule: str, cron_expr: str, tz: str, description: str) -> None:
        with self._lock:
            self._c.execute(
                "INSERT INTO reminder_recurrence (reminder_id,rule,cron_expr,tz,description) VALUES (?,?,?,?,?) "
                "ON CONFLICT(reminder_id) DO UPDATE SET rule=excluded.rule, cron_expr=excluded.cron_expr, "
                "tz=excluded.tz, description=excluded.description",
                (rid, rule, cron_expr, tz, description),
            )
            self._c.commit()

    def get_recurrence(self, rid: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._c.execute("SELECT * FROM reminder_recurrence WHERE reminder_id=?", (rid,)).fetchone()
        return dict(row) if row else None

    def repeats_for_chat(self, chat_id: str) -> dict[str, str]:
        with self._lock:
            rows = self._c.execute(
                "SELECT q.reminder_id, q.description FROM reminder_recurrence q "
                "JOIN reminders r ON r.id=q.reminder_id WHERE r.chat_id=? AND r.status='pending'",
                (str(chat_id),),
            ).fetchall()
        return {row[0]: row[1] for row in rows}

    def clear_recurrence(self, rid: str) -> None:
        with self._lock:
            self._c.execute("DELETE FROM reminder_recurrence WHERE reminder_id=?", (rid,))
            self._c.commit()

    def add_skip(self, rid: str) -> None:
        with self._lock:
            self._c.execute("UPDATE reminder_recurrence SET skip_next=skip_next+1 WHERE reminder_id=?", (rid,))
            self._c.commit()

    def stamp_occurrence(self, rid: str, when_iso: str) -> bool:
        """Record an occurrence. True means the user skipped this one, so nothing is delivered."""
        with self._lock:
            row = self._c.execute(
                "SELECT skip_next FROM reminder_recurrence WHERE reminder_id=?", (rid,)
            ).fetchone()
            skipped = bool(row and row[0] > 0)
            self._c.execute(
                "UPDATE reminder_recurrence SET skip_next=MAX(skip_next-?,0), last_fired_at=? WHERE reminder_id=?",
                (1 if skipped else 0, None if skipped else when_iso, rid),
            )
            self._c.commit()
        return skipped

    def last_fired(self, chat_id: str, needle: str | None = None) -> Reminder | None:
        """Most recent reminder that fired: a finished one-off or a series that has fired."""
        sql = (
            "SELECT r.* FROM reminders r LEFT JOIN reminder_recurrence q ON q.reminder_id=r.id "
            "WHERE r.chat_id=? AND r.list_item_id IS NULL "
            "AND (r.status='fired' OR (r.status='pending' AND q.last_fired_at IS NOT NULL))"
        )
        args: list[str] = [str(chat_id)]
        if needle and needle.strip():
            sql += " AND r.text LIKE ?"
            args.append(f"%{needle.strip()}%")
        sql += " ORDER BY COALESCE(q.last_fired_at, r.due_at_utc) DESC LIMIT 1"
        with self._lock:
            return self._one(self._c.execute(sql, args).fetchone())


class ReminderService:
    def __init__(
        self,
        data_dir: Path,
        *,
        deliver: Callable[[str, str], Awaitable[None]] | None = None,
        now_ms: Callable[[], int] | None = None,
        schedule_reminders: bool = True,
    ) -> None:
        self._data_dir = data_dir
        self._schedule_reminders = schedule_reminders
        nb = data_dir / "nb"
        nb.mkdir(parents=True, exist_ok=True)
        get_hearth_db(data_dir)
        self.store = SQLiteReminderStore(resolve_hearth_db_path(data_dir))
        self._cron = CronService(nb / "cron" / "jobs.json", on_job=self._on_job)
        self._deliver = deliver
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        await self._cron.start()
        known = {j.id: j for j in self._cron.list_jobs(include_disabled=True)}
        pending = self.store.list_pending()
        for r in pending:
            jid = f"hearth-rem-{r.id}"
            if self._can_schedule(r) and (jid not in known or (r.list_item_id and not known[jid].state.next_run_at_ms)):
                self._schedule(r)
        if important_dates.enabled():
            self._cron.register_system_job(
                CronJob(
                    id=important_dates.JOB_ID,
                    name="Important dates",
                    schedule=CronSchedule(kind="every", every_ms=60_000),
                    payload=CronPayload(kind="system_event", message="Check important dates"),
                )
            )
        elif important_dates.JOB_ID in known:
            self._cron.remove_system_job(important_dates.JOB_ID)
        self._started = True

    async def stop(self) -> None:
        if self._started:
            self._cron.stop()
            self.store.close()
            self._started = False

    def _can_schedule(self, reminder: Reminder) -> bool:
        from hearth_nb.lists.runtime import list_deadlines_enabled
        return list_deadlines_enabled() if reminder.list_item_id is not None else self._schedule_reminders

    def _schedule(self, r: Reminder) -> None:
        due_ms = int(datetime.fromisoformat(r.due_at_utc).astimezone(timezone.utc).timestamp() * 1000)
        now = self._now_ms()
        if r.list_item_id is not None and due_ms <= now:
            due_ms = now + 1_000  # nanobot needs a future instant to recover a missed one-shot.
        if (rec := self.store.get_recurrence(r.id)) is not None:
            self._cron.register_system_job(
                CronJob(
                    id=f"hearth-rem-{r.id}",
                    name=f"reminder:{r.text[:32]}",
                    schedule=CronSchedule(kind="cron", expr=rec["cron_expr"], tz=rec["tz"]),
                    payload=CronPayload(
                        kind="system_event", message=f"Reminder: {r.text}", origin_chat_id=r.chat_id
                    ),
                    created_at_ms=now,
                    updated_at_ms=now,
                    delete_after_run=False,
                )
            )
            return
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
        self._cron.enable_job(f"hearth-snooze-{rid}", False)

    async def _on_job(self, job: CronJob) -> None:
        if job.id == important_dates.JOB_ID:
            if important_dates.enabled() and self._deliver:
                await important_dates.deliver_due(get_hearth_db(self._data_dir), self._now_ms(), self._deliver)
            return
        if self._schedule_reminders and job.id.startswith("hearth-snooze-"):
            row = self.store.get(job.id.removeprefix("hearth-snooze-"))
            if row is None or row.status in ("canceled", "completed"):
                raise CronJobSkippedError("done")
            if self._deliver:
                await self._deliver(row.chat_id, job.payload.message or row.text)
            return
        if not job.id.startswith("hearth-rem-"):
            raise CronJobSkippedError("skip")
        rid = job.id.removeprefix("hearth-rem-")
        row = self.store.get(rid)
        if row and self._can_schedule(row) and row.status == "pending" and self.store.get_recurrence(rid) is not None:
            fired_iso = datetime.fromtimestamp(self._now_ms() / 1000, timezone.utc).isoformat()
            if self.store.stamp_occurrence(rid, fired_iso):
                raise CronJobSkippedError("skipped occurrence")
            if self._deliver:
                await self._deliver(row.chat_id, job.payload.message or row.text)
            return
        if row is None or row.status != "pending" or not self._can_schedule(row) or not self.store.mark_fired(rid):
            raise CronJobSkippedError("done")
        if self._deliver:
            await self._deliver(row.chat_id, job.payload.message or row.text)

    async def create(
        self, *, chat_id: str, source_message_id: str, text: str, due: ParsedDue, tz: str
    ) -> tuple[Reminder, str]:
        return self.create_now(chat_id=chat_id, source_message_id=source_message_id, text=text, due=due, tz=tz)

    def create_now(
        self, *, chat_id: str, source_message_id: str, text: str, due: ParsedDue, tz: str
    ) -> tuple[Reminder, str]:
        """For an approved action, which runs in plain code on the loop that holds the timers."""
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

    async def create_recurring(
        self, *, chat_id: str, source_message_id: str, text: str, rule: str, due_local: datetime, tz: str
    ) -> tuple[Reminder, str]:
        from hearth_nb.reminders import recurrence

        if prev := self.store.get_by_source_message(source_message_id):
            return prev, f"Reminder already set: {prev.text}."
        expr = recurrence.cron_expression(rule, due_local)
        description = recurrence.describe(rule, due_local)
        first = recurrence.next_after(expr, tz, datetime.fromtimestamp(self._now_ms() / 1000, timezone.utc))
        row = Reminder(
            id=self.store.new_id(),
            source_message_id=source_message_id,
            chat_id=str(chat_id),
            text=text.strip(),
            due_at_utc=first.isoformat(),
            tz=tz,
            status="pending",
            created_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        )
        stored = self.store.upsert(row)
        self.store.set_recurrence(stored.id, rule, expr, tz, description)
        self._schedule(stored)
        when = first.astimezone(ZoneInfo(tz)).strftime("%a %b %d at %I:%M %p")
        return stored, f"Recurring reminder set, {description}: {stored.text}. Next one: {when}."

    def reanchor(self, rid: str, due_local: datetime) -> str | None:
        """A series changed time of day: same rule, new clock time. Returns the new description."""
        from hearth_nb.reminders import recurrence

        rec = self.store.get_recurrence(rid)
        if rec is None:
            return None
        expr = recurrence.cron_expression(rec["rule"], due_local)
        description = recurrence.describe(rec["rule"], due_local)
        self.store.set_recurrence(rid, rec["rule"], expr, rec["tz"], description)
        return description

    def snooze(self, row: Reminder, minutes: int) -> str:
        """Fire a reminder that just went off again after ``minutes``."""
        now_ms = self._now_ms()
        due = datetime.fromtimestamp(now_ms / 1000, timezone.utc) + timedelta(minutes=minutes)
        local = due.astimezone(ZoneInfo(row.tz or "UTC")).strftime("%I:%M %p").lstrip("0")
        if self.store.get_recurrence(row.id) is not None:
            self._cron.register_system_job(
                CronJob(
                    id=f"hearth-snooze-{row.id}",
                    name=f"snooze:{row.text[:32]}",
                    schedule=CronSchedule(kind="at", at_ms=int(due.timestamp() * 1000)),
                    payload=CronPayload(
                        kind="system_event", message=f"Reminder: {row.text}", origin_chat_id=row.chat_id
                    ),
                    state=CronJobState(next_run_at_ms=int(due.timestamp() * 1000)),
                    created_at_ms=now_ms,
                    updated_at_ms=now_ms,
                    delete_after_run=True,
                )
            )
        else:
            updated = Reminder(
                id=row.id,
                source_message_id=row.source_message_id,
                chat_id=row.chat_id,
                text=row.text,
                due_at_utc=due.isoformat(),
                tz=row.tz,
                status="pending",
                created_at=row.created_at,
            )
            self.store.upsert(updated)
            self._schedule(updated)
        return f"Snoozed: {row.text}. I'll remind you again at {local}."


async def stop_reminder_cron() -> None:
    global _ACTIVE
    stop_goal_cron()
    follow_through.stop_delivery()
    from hearth_nb.watch.service import stop_watch_cron

    await stop_watch_cron()
    from hearth_nb.scheduled_tasks.service import stop_scheduled_task_cron

    await stop_scheduled_task_cron()
    from hearth_nb.package_tracking import stop_package_watch

    stop_package_watch()
    from hearth_nb.triggers import stop_triggers

    stop_triggers()
    from hearth_nb.nudges import stop_nudges

    stop_nudges()
    from hearth_nb.quiet_hours import stop_quiet_gate

    stop_quiet_gate()
    if _ACTIVE is not None:
        await _ACTIVE.stop()
        _ACTIVE = None


def get_reminder_service(settings: Any, *, for_delivery: bool = False) -> ReminderService | None:
    from hearth_nb.lists.runtime import list_deadlines_enabled
    global _ACTIVE
    reminders_enabled = nb_reminders_enabled()
    if not (reminders_enabled or (for_delivery and (important_dates.enabled() or list_deadlines_enabled()))):
        return None
    if _ACTIVE is None:
        _ACTIVE = ReminderService(settings.data_dir, schedule_reminders=reminders_enabled)
    return _ACTIVE


def reset_reminder_service_for_tests() -> None:
    global _ACTIVE
    _ACTIVE = None


async def ensure_reminder_timers(settings: Any, deliver: Callable[[str, str], Awaitable[None]]) -> None:
    """Make sure reminders will be delivered, without starting anything that may use the web."""
    svc = get_reminder_service(settings)
    if svc is None:
        return
    if svc._deliver is None:  # noqa: SLF001
        svc._deliver = deliver  # noqa: SLF001
    await svc.start()


async def ensure_reminder_delivery(
    settings: Any,
    deliver: Callable[[str, str], Awaitable[None]],
    *,
    goal_delivery: Callable[[str, str], Awaitable[None]] | None = None,
    chat_allowed: Callable[[str], bool] | None = None,
) -> ReminderService | None:
    """Attach Telegram (or test) delivery and start cron for pending rows."""
    from hearth_nb.quiet_hours import ensure_quiet_gate

    quiet = ensure_quiet_gate(settings, deliver, chat_allowed=chat_allowed)
    proactive = quiet.wrap(deliver) if quiet else deliver
    await follow_through.start_delivery(settings, goal_delivery)
    if goals_enabled():
        from hearth_nb.channels.telegram import telegram_chat_allowed

        async def deliver_goal(chat_id: str, body: str) -> None:
            allowed = chat_allowed(chat_id) if chat_allowed else telegram_chat_allowed(
                int(chat_id), allowed=settings.telegram_allowed_chat_ids,
                unrestricted=settings.telegram_allow_unrestricted,
            )
            if not allowed:
                raise PermissionError("Goal check-in chat is unavailable")
            send = goal_delivery or deliver
            await (quiet.wrap(send) if quiet else send)(chat_id, body)

        try:
            await ensure_goal_cron(settings.data_dir, deliver_goal)
        except Exception:
            _LOG.warning("Could not start goal check-ins")
    from hearth_nb.watch.service import ensure_watch_delivery

    await ensure_watch_delivery(settings, proactive)  # HEA-88; no-op when its flag is off
    from hearth_nb.scheduled_tasks.service import ensure_scheduled_task_delivery

    await ensure_scheduled_task_delivery(settings, proactive, chat_allowed=chat_allowed)
    from hearth_nb.package_tracking import start_package_watch  # HEA-100, even with reminders off

    start_package_watch(settings, proactive)
    from hearth_nb.triggers import ensure_triggers  # HEA-492; no-op when its flag is off

    ensure_triggers(settings, proactive, urgent=deliver)
    from hearth_nb.nudges import ensure_nudges  # HEA-497; no-op when its flag is off

    ensure_nudges(settings, proactive)
    svc = get_reminder_service(settings, for_delivery=True)
    if svc is None:
        return None
    svc._deliver = deliver  # noqa: SLF001
    await svc.start()
    return svc
