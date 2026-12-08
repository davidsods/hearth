"""Optional daily backup cron for hearth-nb (HEA-105)."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from nanobot.cron.service import CronService
from nanobot.cron.types import CronJob, CronJobState, CronPayload, CronSchedule

from hearth_nb.local_backup import backup_enabled, run_backup_now

logger = logging.getLogger(__name__)

_BACKUP_JOB_ID = "hearth-nb-daily-backup"
_ACTIVE: BackupCron | None = None


class BackupCron:
    def __init__(self, data_dir: Path) -> None:
        nb = Path(data_dir).expanduser() / "nb"
        nb.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._data_dir = Path(data_dir).expanduser().resolve()
        self._cron = CronService(nb / "cron" / "backup_jobs.json", on_job=self._on_job)
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        await self._cron.start()
        now = int(time.time() * 1000)
        self._cron.register_system_job(
            CronJob(
                id=_BACKUP_JOB_ID,
                name="hearth-nb-daily-backup",
                schedule=CronSchedule(kind="cron", expr="15 3 * * *", tz="UTC"),
                payload=CronPayload(kind="system_event", message="nb-backup"),
                state=CronJobState(next_run_at_ms=now),
                created_at_ms=now,
                updated_at_ms=now,
            )
        )
        self._started = True

    async def stop(self) -> None:
        if self._started:
            self._cron.stop()
            self._started = False

    async def _on_job(self, job: CronJob) -> None:
        if job.id != _BACKUP_JOB_ID:
            return
        try:
            run_backup_now(self._data_dir)
        except Exception:
            logger.exception("scheduled hearth-nb backup failed")


async def start_backup_cron(settings: Any) -> BackupCron | None:
    if not backup_enabled():
        return None
    global _ACTIVE
    if _ACTIVE is None:
        _ACTIVE = BackupCron(settings.data_dir)
    await _ACTIVE.start()
    return _ACTIVE


async def stop_backup_cron() -> None:
    global _ACTIVE
    if _ACTIVE is not None:
        await _ACTIVE.stop()
        _ACTIVE = None


def reset_backup_cron_for_tests() -> None:
    global _ACTIVE
    _ACTIVE = None