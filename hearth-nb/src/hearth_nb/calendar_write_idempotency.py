"""Idempotent calendar writes keyed by approval id (HEA-97)."""

from __future__ import annotations

import os
import sqlite3
import threading
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path

_LOCK = threading.RLock()
_HANDLES: dict[str, sqlite3.Connection] = {}

_TABLE = """
CREATE TABLE IF NOT EXISTS calendar_write_by_approval (
    approval_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    action TEXT NOT NULL,
    outcome_message TEXT NOT NULL,
    written_at TEXT NOT NULL
)
"""


class CalendarWriteIdempotency(str, Enum):
    OK = "ok"
    DUPLICATE = "duplicate"
    IN_FLIGHT = "in_flight"
    EVENT_MISMATCH = "event_mismatch"


_EXECUTING = "__executing__"


def _db_path() -> Path:
    data = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
    return data / "nb" / "calendar-write-idempotency.db"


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


def reset_calendar_write_idempotency_for_tests() -> None:
    with _LOCK:
        for conn in _HANDLES.values():
            conn.execute("DELETE FROM calendar_write_by_approval")
            conn.commit()
        _HANDLES.clear()


def get_bound_event_id(approval_id: str) -> str | None:
    """Event id fixed at reservation time (updates). None when absent."""
    aid = str(approval_id or "").strip()
    if not aid:
        return None
    with _LOCK:
        conn = _connection()
        row = conn.execute(
            "SELECT event_id FROM calendar_write_by_approval WHERE approval_id=?",
            (aid,),
        ).fetchone()
    if row is None:
        return None
    eid = str(row[0] or "").strip()
    return eid or None


def reserve_calendar_write_approval(
    approval_id: str,
    *,
    action: str,
    bound_event_id: str = "",
) -> None:
    """Bind an approval id before the user says yes (outcome empty, not executing)."""
    aid = str(approval_id or "").strip()
    if not aid:
        return
    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    with _LOCK:
        conn = _connection()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT event_id FROM calendar_write_by_approval WHERE approval_id=?",
                (aid,),
            ).fetchone()
            want = str(bound_event_id or "").strip()
            if row is None:
                conn.execute(
                    "INSERT INTO calendar_write_by_approval "
                    "(approval_id, event_id, action, outcome_message, written_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (aid, want, action, "", stamp),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def abandon_calendar_write(approval_id: str) -> None:
    """Drop an in-flight reservation (failed write) so a retry can proceed."""
    aid = str(approval_id or "").strip()
    if not aid:
        return
    with _LOCK:
        conn = _connection()
        conn.execute(
            "DELETE FROM calendar_write_by_approval "
            "WHERE approval_id=? AND outcome_message IN ('', ?)",
            (aid, _EXECUTING),
        )
        conn.commit()


def begin_calendar_write(
    approval_id: str,
    *,
    action: str,
    bound_event_id: str = "",
) -> tuple[CalendarWriteIdempotency, str | None, str | None]:
    """Reserve an approval id before EventKit write. Returns prior event_id/outcome on DUPLICATE."""
    aid = str(approval_id or "").strip()
    if not aid:
        return CalendarWriteIdempotency.OK, None, None
    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    with _LOCK:
        conn = _connection()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT event_id, outcome_message FROM calendar_write_by_approval WHERE approval_id=?",
                (aid,),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO calendar_write_by_approval "
                    "(approval_id, event_id, action, outcome_message, written_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        aid,
                        str(bound_event_id or "").strip(),
                        action,
                        _EXECUTING,
                        stamp,
                    ),
                )
                conn.commit()
                return CalendarWriteIdempotency.OK, None, None
            stored_event_id = str(row[0] or "")
            outcome = str(row[1] or "")
            want = str(bound_event_id or "").strip()
            if want and stored_event_id and want != stored_event_id:
                conn.commit()
                return CalendarWriteIdempotency.EVENT_MISMATCH, stored_event_id, None
            if outcome and outcome != _EXECUTING:
                conn.commit()
                return (
                    CalendarWriteIdempotency.DUPLICATE,
                    stored_event_id or None,
                    outcome,
                )
            if outcome == _EXECUTING:
                conn.commit()
                return CalendarWriteIdempotency.IN_FLIGHT, None, None
            claimed = conn.execute(
                "UPDATE calendar_write_by_approval "
                "SET outcome_message=?, written_at=? "
                "WHERE approval_id=? AND outcome_message=''",
                (_EXECUTING, stamp, aid),
            )
            conn.commit()
            if claimed.rowcount == 1:
                return CalendarWriteIdempotency.OK, None, None
            return CalendarWriteIdempotency.IN_FLIGHT, None, None
        except Exception:
            conn.rollback()
            raise


def complete_calendar_write(
    approval_id: str,
    *,
    event_id: str,
    outcome_message: str,
    action: str,
) -> None:
    aid = str(approval_id or "").strip()
    if not aid:
        return
    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    with _LOCK:
        conn = _connection()
        conn.execute(
            "INSERT INTO calendar_write_by_approval "
            "(approval_id, event_id, action, outcome_message, written_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(approval_id) DO UPDATE SET "
            "event_id=excluded.event_id, "
            "action=excluded.action, "
            "outcome_message=excluded.outcome_message, "
            "written_at=excluded.written_at",
            (aid, str(event_id), action, outcome_message, stamp),
        )
        conn.commit()