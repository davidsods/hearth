"""SQLite reminder persistence in hearth.db (HEA-48)."""

from __future__ import annotations

import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from hearth_daemon.reminders.models import Reminder, ReminderStatus


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class ReminderStore(Protocol):
    def list_due(self, now_utc: str) -> list[Reminder]: ...
    def mark_fired(self, reminder_id: str, fired_at: str) -> None: ...
    def snooze(self, reminder_id: str, until: str) -> None: ...
    def complete(self, reminder_id: str) -> None: ...
    def get(self, reminder_id: str) -> Reminder | None: ...
    def upsert(self, reminder: Reminder) -> Reminder: ...


class SQLiteReminderStore:
    """Persistent reminders table (source of truth for HEA-48)."""

    def __init__(self, db_path: str | Path) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS reminders (
                    id TEXT PRIMARY KEY,
                    source_message_id TEXT NOT NULL UNIQUE,
                    chat_id TEXT NOT NULL,
                    text TEXT NOT NULL,
                    due_at_utc TEXT NOT NULL,
                    tz TEXT NOT NULL,
                    recurrence TEXT,
                    status TEXT NOT NULL CHECK (
                        status IN ('pending', 'fired', 'completed', 'canceled', 'snoozed')
                    ),
                    created_at TEXT NOT NULL,
                    fired_at TEXT,
                    snoozed_until TEXT,
                    eventkit_id TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_reminders_chat_status
                    ON reminders (chat_id, status);
                CREATE INDEX IF NOT EXISTS idx_reminders_due_pending
                    ON reminders (status, due_at_utc);
                """
            )
            self._conn.commit()

    @staticmethod
    def _row_to_reminder(row: sqlite3.Row) -> Reminder:
        return Reminder(
            id=str(row["id"]),
            source_message_id=str(row["source_message_id"]),
            chat_id=str(row["chat_id"]),
            text=str(row["text"]),
            due_at_utc=str(row["due_at_utc"]),
            tz=str(row["tz"]),
            recurrence=row["recurrence"],
            status=row["status"],  # type: ignore[arg-type]
            created_at=str(row["created_at"]),
            fired_at=row["fired_at"],
            snoozed_until=row["snoozed_until"],
            eventkit_id=row["eventkit_id"],
        )

    def get_by_source_message(self, source_message_id: str) -> Reminder | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM reminders WHERE source_message_id = ?",
                (source_message_id,),
            ).fetchone()
        return self._row_to_reminder(row) if row else None

    def list_for_chat(
        self, chat_id: str, *, statuses: frozenset[ReminderStatus] | None = None
    ) -> list[Reminder]:
        statuses = statuses or frozenset({"pending", "snoozed"})
        placeholders = ",".join("?" for _ in statuses)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM reminders WHERE chat_id = ? AND status IN ({placeholders}) "
                "ORDER BY due_at_utc ASC",
                (str(chat_id), *sorted(statuses)),
            ).fetchall()
        return [self._row_to_reminder(r) for r in rows]

    def list_due(self, now_utc: str) -> list[Reminder]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM reminders WHERE status = 'pending' AND due_at_utc <= ? "
                "ORDER BY due_at_utc ASC",
                (now_utc,),
            ).fetchall()
        return [self._row_to_reminder(r) for r in rows]

    def mark_fired(self, reminder_id: str, fired_at: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE reminders SET status = 'fired', fired_at = ? WHERE id = ?",
                (fired_at, reminder_id),
            )
            self._conn.commit()

    def snooze(self, reminder_id: str, until: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE reminders SET status = 'snoozed', snoozed_until = ? WHERE id = ?",
                (until, reminder_id),
            )
            self._conn.commit()

    def complete(self, reminder_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE reminders SET status = 'completed' WHERE id = ?",
                (reminder_id,),
            )
            self._conn.commit()

    def cancel(self, reminder_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE reminders SET status = 'canceled' WHERE id = ?",
                (reminder_id,),
            )
            self._conn.commit()

    def get(self, reminder_id: str) -> Reminder | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM reminders WHERE id = ?",
                (reminder_id,),
            ).fetchone()
        return self._row_to_reminder(row) if row else None

    def upsert(self, reminder: Reminder) -> Reminder:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO reminders (
                    id, source_message_id, chat_id, text, due_at_utc, tz,
                    recurrence, status, created_at, fired_at, snoozed_until, eventkit_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_message_id) DO UPDATE SET
                    text = excluded.text,
                    due_at_utc = excluded.due_at_utc,
                    tz = excluded.tz,
                    recurrence = excluded.recurrence,
                    status = excluded.status,
                    eventkit_id = COALESCE(excluded.eventkit_id, reminders.eventkit_id)
                """,
                (
                    reminder.id,
                    reminder.source_message_id,
                    reminder.chat_id,
                    reminder.text,
                    reminder.due_at_utc,
                    reminder.tz,
                    reminder.recurrence,
                    reminder.status,
                    reminder.created_at,
                    reminder.fired_at,
                    reminder.snoozed_until,
                    reminder.eventkit_id,
                ),
            )
            self._conn.commit()
        stored = self.get(reminder.id) or reminder
        return stored

    def find_pending_by_text(
        self, chat_id: str, text_substring: str
    ) -> list[Reminder]:
        like = f"%{text_substring.strip()}%"
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM reminders WHERE chat_id = ? AND status IN ('pending','snoozed') "
                "AND text LIKE ? ORDER BY created_at DESC",
                (str(chat_id), like),
            ).fetchall()
        return [self._row_to_reminder(r) for r in rows]

    def new_id(self) -> str:
        return str(uuid.uuid4())