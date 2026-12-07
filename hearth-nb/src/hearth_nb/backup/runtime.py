"""Nightly backup cron for hearth-nb (nanobot CronService)."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Callable

from nanobot.cron.service import CronJobSkippedError, CronService
from nanobot.cron.types import CronJob, CronJobState, CronPayload, CronSchedule

from hearth_nb.backup.service import nb_backup_enabled, run_backup

logger = logging.getLogger(__name__)

_ACTIVE: BackupCronService | None = None
JOB_ID = "hearth-nb-nightly-backup"


class BackupCronService:
    def __init__(self, data_dir: Path, *, now_ms: Callable[[], int] | None = None) -> None:
        nb = data_dir / "nb"
        nb.mkdir(parents=True, exist_ok=True)
        self.data_dir = data_dir
        self._cron = CronService(nb / "cron" / "jobs.json", on_job=self._on_job)
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        await self._cron.start()
        existing = {j.id for j in self._cron.list_jobs(include_disabled=True)}
        if JOB_ID not in existing:
            now = self._now_ms()
            self._cron.register_system_job(
                CronJob(
                    id=JOB_ID,
                    name="hearth-nb-nightly-backup",
                    schedule=CronSchedule(kind="cron", expr="0 3 * * *", tz="UTC"),
                    payload=CronPayload(kind="system_event", message="nightly-backup"),
                    state=CronJobState(next_run_at_ms=now),
                    created_at_ms=now,
                    updated_at_ms=now,
                    delete_after_run=False,
                )
            )
        self._started = True

    async def stop(self) -> None:
        if self._started:
            self._cron.stop()
            self._started = False

    async def _on_job(self, job: CronJob) -> None:
        if job.id != JOB_ID:
            raise CronJobSkippedError("skip")
        try:
            bundle = run_backup(self.data_dir)
            logger.info("nightly backup ok dir=%s", bundle.directory)
        except Exception:
            logger.exception("nightly backup failed")


def get_backup_service(settings: Any) -> BackupCronService | None:
    global _ACTIVE
    if not nb_backup_enabled():
        return None
    if _ACTIVE is None:
        _ACTIVE = BackupCronService(Path(settings.data_dir))
    return _ACTIVE


async def stop_backup_cron() -> None:
    global _ACTIVE
    if _ACTIVE is not None:
        await _ACTIVE.stop()


def reset_backup_service_for_tests() -> None:
    global _ACTIVE
    _ACTIVE = None