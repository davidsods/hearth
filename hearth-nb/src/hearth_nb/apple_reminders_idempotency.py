"""Idempotent Apple Reminders writes keyed by approval id (HEA-256)."""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path

_LOCK = threading.RLock()
_HANDLES: dict[str, sqlite3.Connection] = {}
_TABLE = """
CREATE TABLE IF NOT EXISTS apple_reminders_by_approval (
    approval_id TEXT PRIMARY KEY,
    reminder_id TEXT NOT NULL,
    outcome_message TEXT NOT NULL,
    written_at TEXT NOT NULL
)
"""
_EXECUTING = "__executing__"


class AppleReminderWriteIdempotency(str, Enum):
    OK = "ok"
    DUPLICATE = "duplicate"
    IN_FLIGHT = "in_flight"


def _db_path() -> Path:
    from hearth_nb.settings import get_settings

    data = Path(get_settings().data_dir).expanduser()
    return data / "nb" / "apple-reminders-idempotency.db"


def _connection() -> sqlite3.Connection:
    path = _db_path()
    key = str(path.expanduser().resolve())
    with _LOCK:
        existing = _HANDLES.get(key)
        if existing is not None:
            return existing
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), check_same_thread=False, timeout=5.0)
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute(_TABLE)
        conn.commit()
        _HANDLES[key] = conn
        return conn


def reset_apple_reminders_idempotency_for_tests() -> None:
    with _LOCK:
        for conn in _HANDLES.values():
            conn.execute("DELETE FROM apple_reminders_by_approval")
            conn.commit()
        _HANDLES.clear()


def reserve_apple_reminder_approval(approval_id: str) -> None:
    aid = str(approval_id or "").strip()
    if not aid:
        return
    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    with _LOCK:
        conn = _connection()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT reminder_id FROM apple_reminders_by_approval WHERE approval_id=?",
                (aid,),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO apple_reminders_by_approval "
                    "(approval_id, reminder_id, outcome_message, written_at) VALUES (?, ?, ?, ?)",
                    (aid, "", "", stamp),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def abandon_apple_reminder_approval(approval_id: str) -> None:
    aid = str(approval_id or "").strip()
    if not aid:
        return
    with _LOCK:
        conn = _connection()
        conn.execute(
            "DELETE FROM apple_reminders_by_approval "
            "WHERE approval_id=? AND outcome_message IN ('', ?)",
            (aid, _EXECUTING),
        )
        conn.commit()


def begin_apple_reminder_write(
    approval_id: str,
) -> tuple[AppleReminderWriteIdempotency, str | None, str | None]:
    aid = str(approval_id or "").strip()
    if not aid:
        return AppleReminderWriteIdempotency.OK, None, None
    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    with _LOCK:
        conn = _connection()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT reminder_id, outcome_message FROM apple_reminders_by_approval WHERE approval_id=?",
                (aid,),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO apple_reminders_by_approval "
                    "(approval_id, reminder_id, outcome_message, written_at) VALUES (?, ?, ?, ?)",
                    (aid, "", _EXECUTING, stamp),
                )
                conn.commit()
                return AppleReminderWriteIdempotency.OK, None, None
            rid, outcome = str(row[0] or ""), str(row[1] or "")
            if outcome and outcome != _EXECUTING:
                conn.commit()
                return AppleReminderWriteIdempotency.DUPLICATE, rid or None, outcome
            if outcome == _EXECUTING:
                conn.commit()
                return AppleReminderWriteIdempotency.IN_FLIGHT, None, None
            conn.execute(
                "UPDATE apple_reminders_by_approval SET outcome_message=?, written_at=? WHERE approval_id=?",
                (_EXECUTING, stamp, aid),
            )
            conn.commit()
            return AppleReminderWriteIdempotency.OK, None, None
        except Exception:
            conn.rollback()
            raise


def finish_apple_reminder_write(
    approval_id: str, *, reminder_id: str, outcome_message: str
) -> None:
    aid = str(approval_id or "").strip()
    if not aid:
        return
    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    with _LOCK:
        conn = _connection()
        conn.execute(
            "UPDATE apple_reminders_by_approval SET reminder_id=?, outcome_message=?, written_at=? "
            "WHERE approval_id=?",
            (str(reminder_id or ""), outcome_message, stamp, aid),
        )
        conn.commit()