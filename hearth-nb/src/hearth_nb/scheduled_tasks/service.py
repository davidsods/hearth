"""Clock tick for scheduled tasks (HEA-336 slice 3b).

One nanobot cron tick per minute; due slots live in ``hearth.db``. A slot is claimed
(atomically) before the run, so a restart or a slow run never fires it twice. A failed
run sends one short notice; the slot stays consumed so it never retries in a loop.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

from nanobot.cron.service import CronService
from nanobot.cron.types import CronJob, CronJobState, CronPayload, CronSchedule

from hearth_nb import connection_scopes
from hearth_nb.idle_scheduler import foreground
from hearth_nb.quiet_hours import active_gate
from hearth_nb.routine_manager import record_outcome
from hearth_nb.scheduled_tasks.store import ScheduledJob, SQLiteScheduledJobStore
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.store.db import resolve_hearth_db_path

logger = logging.getLogger(__name__)

_TICK_MS = 60_000
_RUN_TIMEOUT_S = 240
_ACTIVE: ScheduledTaskService | None = None

Deliver = Callable[[str, str], Awaitable[None]]
Runner = Callable[[ScheduledJob], Awaitable[Any]]


def service_running() -> bool:
    return _ACTIVE is not None and _ACTIVE.running


class ScheduledTaskService:
    def __init__(
        self,
        data_dir: Path,
        *,
        runner: Runner,
        deliver: Deliver,
        confirm_shown: Callable[[str], None] | None = None,
        chat_allowed: Callable[[str], bool] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._data_dir = Path(data_dir).expanduser()
        self._store = SQLiteScheduledJobStore(resolve_hearth_db_path(self._data_dir))
        self._runner = runner
        self._deliver = deliver
        self._confirm_shown = confirm_shown
        self._chat_allowed = chat_allowed
        self._clock = clock
        self._lock = asyncio.Lock()
        self._cron: CronService | None = None
        self._cron_path = self._data_dir / "nb" / "cron" / "scheduled_task_jobs.json"

    @property
    def running(self) -> bool:
        return self._cron is not None

    async def tick(self) -> None:
        if self._lock.locked():
            return  # the previous tick is still running; the next one picks up what is due
        async with self._lock:
            for job, slot_ms in self._store.due(int(self._clock() * 1000)):
                if self._chat_allowed is not None and not self._chat_allowed(job.chat_id):
                    continue
                quiet = active_gate()
                if quiet is not None and not job.read_only and quiet.holding(job.chat_id):
                    continue  # it may ask for approval, which must be seen first; it runs once quiet hours end
                async with foreground(self._data_dir):
                    # Pairing can change while foreground() waits; recheck before claiming.
                    if self._chat_allowed is not None and not self._chat_allowed(job.chat_id):
                        continue
                    if not self._store.claim_slot(job.id, slot_ms, version=job.updated_ms):
                        continue
                    await self._fire(job)

    def _record(self, job: ScheduledJob, outcome: Literal["update", "nothing", "failed"]) -> None:
        record_outcome(self._data_dir, f"scheduled:{job.id}", outcome, self._clock())

    async def _fire(self, job: ScheduledJob) -> None:
        quiet = active_gate()
        reasons: list[str] = []
        token = connection_scopes.paused.set(reasons)
        try:
            result = await asyncio.wait_for(self._runner(job), timeout=_RUN_TIMEOUT_S)
            if reasons:  # before the news check: this notice must reach the user
                if self._store.set_pause(replace(job, paused_until_ms=-1), now_ms=int(self._clock() * 1000)):
                    try:
                        await self._deliver(job.chat_id, redact_secrets(f"Scheduled check paused ({job.schedule_text}). {reasons[0]}"))
                    except Exception:  # noqa: BLE001 — already paused; do not fall through to the retry promise
                        logger.warning("scheduled task pause notice not delivered")
                return
            body = redact_secrets(result.reply).strip()
            if quiet is not None and not result.held_approval and not await quiet.has_news(job.id, job.request_text, body):
                self._record(job, "nothing")
                return
            # An approval prompt is never held: it is marked as shown right after this send.
            send = quiet.deliver if quiet is not None and result.held_approval else self._deliver
            await send(job.chat_id, f"Scheduled ({job.schedule_text}):\n{body or '(nothing to report)'}")
            self._record(job, "update" if body else "nothing")
            if quiet is not None:
                quiet.remember_report(job.id, body)
            if result.held_approval and self._confirm_shown is not None:
                self._confirm_shown(job.chat_id)
        except Exception as exc:  # noqa: BLE001 — one failed job must not stop the others
            logger.warning("scheduled task failed: %s", type(exc).__name__)
            self._record(job, "failed")
            notice = f"I couldn't run your scheduled task ({job.schedule_text}). It will run again at its next time."
            try:
                if quiet is not None and quiet.is_repeat(job.id, notice):
                    return
                await self._deliver(job.chat_id, notice)
                if quiet is not None:
                    quiet.remember_report(job.id, notice)
            except Exception:  # noqa: BLE001
                logger.warning("scheduled task failure notice not delivered")
        finally:
            connection_scopes.paused.reset(token)

    async def start(self) -> None:
        if self._cron is not None:
            return
        self._cron_path.parent.mkdir(parents=True, exist_ok=True)
        cron = CronService(self._cron_path, on_job=self._on_job)
        await cron.start()
        now = int(time.time() * 1000)
        cron.register_system_job(
            CronJob(
                id="hearth-nb-scheduled-tasks",
                name="hearth-nb-scheduled-tasks",
                schedule=CronSchedule(kind="every", every_ms=_TICK_MS),
                payload=CronPayload(kind="system_event", message="nb-scheduled-tasks"),
                state=CronJobState(next_run_at_ms=now + _TICK_MS),
                created_at_ms=now,
                updated_at_ms=now,
            )
        )
        self._cron = cron

    async def stop(self) -> None:
        if self._cron is not None:
            self._cron.stop()
            self._cron = None

    async def _on_job(self, job: CronJob) -> None:
        await self.tick()


def chat_allowed_for(settings: Any) -> Callable[[str], bool]:
    from hearth_nb.channels.telegram import telegram_chat_allowed

    def allowed(chat_id: str) -> bool:
        try:
            return telegram_chat_allowed(
                int(chat_id),
                allowed=settings.telegram_allowed_chat_ids,
                unrestricted=settings.telegram_allow_unrestricted,
            )
        except ValueError:
            return False

    return allowed


async def ensure_scheduled_task_delivery(settings: Any, deliver: Deliver, *, chat_allowed: Callable[[str], bool] | None = None) -> None:
    """Start the tick with Telegram delivery. No-op when the flag is off; never raises."""
    global _ACTIVE
    from hearth_nb.scheduled_tasks import scheduled_tasks_enabled

    if not scheduled_tasks_enabled() or _ACTIVE is not None:
        return
    try:
        from hearth_nb.channels.telegram_approvals import approval_gate_for
        from hearth_nb.scheduled_tasks.runner import run_scheduled_request
        from hearth_nb.tools.pool import build_hearth_tool_pool

        gate = approval_gate_for(settings)

        async def runner(job: ScheduledJob) -> Any:
            return await run_scheduled_request(
                job,
                settings=settings,
                tool_pool=build_hearth_tool_pool(settings),
                approval_gate=gate,
            )

        service = ScheduledTaskService(
            settings.data_dir,
            runner=runner,
            deliver=deliver,
            confirm_shown=gate.mark_confirm_shown,
            chat_allowed=chat_allowed if chat_allowed is not None else chat_allowed_for(settings),
        )
        await service.start()
        _ACTIVE = service
    except Exception as exc:  # noqa: BLE001 — never break reminders or the turn
        logger.warning("scheduled task service did not start: %s", type(exc).__name__)


async def stop_scheduled_task_cron() -> None:
    global _ACTIVE
    if _ACTIVE is not None:
        await _ACTIVE.stop()
        _ACTIVE = None
