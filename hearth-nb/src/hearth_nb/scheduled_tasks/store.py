"""SQLite store for scheduled jobs (HEA-336 slice 1)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path

from hearth_nb.scheduled_tasks.schedule import ParsedJob, due_slot_ms
from hearth_nb.store.db import lookup_hearth_handle, open_hearth_connection

MAX_JOBS_PER_CHAT = 20


@dataclass(frozen=True)
class ScheduledJob:
    id: str
    chat_id: str
    cron_expr: str
    tz: str
    schedule_text: str
    request_text: str
    created_at_ms: int
    last_fired_slot_ms: int | None


class TooManyJobsError(RuntimeError):
    pass


class SQLiteScheduledJobStore:
    def __init__(self, path: Path) -> None:
        self.path = path.expanduser()
        # The hearth.db connection is process-wide and cached; this store never
        # closes it. Share its lock so writers from other stores serialize.
        open_hearth_connection(self.path)
        handle = lookup_hearth_handle(self.path)
        assert handle is not None
        self._lock, self._c = handle.lock, handle.conn

    def close(self) -> None:
        """No-op: the shared connection is owned by ``hearth_nb.store.db``."""

    @staticmethod
    def _job(row) -> ScheduledJob:
        return ScheduledJob(
            id=row["id"], chat_id=row["chat_id"], cron_expr=row["cron_expr"], tz=row["tz"],
            schedule_text=row["schedule_text"], request_text=row["request_text"],
            created_at_ms=int(row["created_at_ms"]),
            last_fired_slot_ms=None if row["last_fired_slot_ms"] is None else int(row["last_fired_slot_ms"]),
        )

    def add(self, chat_id: str, job: ParsedJob, *, now_ms: int) -> ScheduledJob:
        with self._lock:
            n = self._c.execute(
                "SELECT COUNT(*) FROM scheduled_jobs WHERE chat_id=?", (str(chat_id),)
            ).fetchone()[0]
            if n >= MAX_JOBS_PER_CHAT:
                raise TooManyJobsError(f"limit of {MAX_JOBS_PER_CHAT} scheduled jobs per chat")
            job_id = uuid.uuid4().hex[:12]
            self._c.execute(
                "INSERT INTO scheduled_jobs (id, chat_id, cron_expr, tz, schedule_text, request_text,"
                " created_at_ms) VALUES (?,?,?,?,?,?,?)",
                (job_id, str(chat_id), job.cron_expr, job.tz, job.schedule_text, job.request_text, now_ms),
            )
            self._c.commit()
        return self.get(job_id)  # type: ignore[return-value]

    def get(self, job_id: str) -> ScheduledJob | None:
        with self._lock:
            row = self._c.execute("SELECT * FROM scheduled_jobs WHERE id=?", (job_id,)).fetchone()
        return None if row is None else self._job(row)

    def list_for_chat(self, chat_id: str) -> list[ScheduledJob]:
        with self._lock:
            rows = self._c.execute(
                "SELECT * FROM scheduled_jobs WHERE chat_id=? ORDER BY created_at_ms, id", (str(chat_id),)
            ).fetchall()
        return [self._job(r) for r in rows]

    def remove(self, job_id: str, chat_id: str) -> bool:
        """Remove only a job owned by ``chat_id``; True when a row was deleted."""
        with self._lock:
            cur = self._c.execute(
                "DELETE FROM scheduled_jobs WHERE id=? AND chat_id=?", (job_id, str(chat_id))
            )
            self._c.commit()
        return cur.rowcount == 1

    def claim_slot(self, job_id: str, slot_ms: int) -> bool:
        """Atomically record a slot as fired. True for exactly one caller per slot."""
        with self._lock:
            cur = self._c.execute(
                "UPDATE scheduled_jobs SET last_fired_slot_ms=? WHERE id=?"
                " AND (last_fired_slot_ms IS NULL OR last_fired_slot_ms < ?)",
                (slot_ms, job_id, slot_ms),
            )
            self._c.commit()
        return cur.rowcount == 1

    def due(self, now_ms: int) -> list[tuple[ScheduledJob, int]]:
        """Jobs with an unfired slot due at ``now_ms``, one (latest) slot each."""
        with self._lock:
            rows = self._c.execute("SELECT * FROM scheduled_jobs ORDER BY created_at_ms, id").fetchall()
        out: list[tuple[ScheduledJob, int]] = []
        for row in rows:
            job = self._job(row)
            slot = due_slot_ms(
                job.cron_expr, job.tz, created_at_ms=job.created_at_ms,
                last_fired_slot_ms=job.last_fired_slot_ms, now_ms=now_ms,
            )
            if slot is not None:
                out.append((job, slot))
        return out
