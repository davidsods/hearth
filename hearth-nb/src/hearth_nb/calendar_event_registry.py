"""Hearth-created calendar events (ids + snapshot for move approval)."""

from __future__ import annotations

import os
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

_LOCK = threading.RLock()
_HANDLES: dict[str, sqlite3.Connection] = {}

_TABLE = """
CREATE TABLE IF NOT EXISTS hearth_calendar_events (
    event_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    start_iso TEXT NOT NULL,
    end_iso TEXT NOT NULL,
    calendar TEXT,
    location TEXT,
    notes TEXT
)
"""


@dataclass(frozen=True)
class StoredCalendarEvent:
    event_id: str
    title: str
    start: datetime
    end: datetime
    calendar: str | None = None
    location: str | None = None
    notes: str | None = None


def _db_path() -> Path:
    data = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
    return data / "nb" / "calendar-events.db"


def _connection() -> sqlite3.Connection:
    key = str(_db_path().expanduser().resolve())
    with _LOCK:
        existing = _HANDLES.get(key)
        if existing is not None:
            return existing
        path = _db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), check_same_thread=False, timeout=5.0)
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute(_TABLE)
        conn.commit()
        _HANDLES[key] = conn
        return conn


def reset_calendar_event_registry_for_tests() -> None:
    with _LOCK:
        for conn in _HANDLES.values():
            conn.execute("DELETE FROM hearth_calendar_events")
            conn.commit()
        _HANDLES.clear()


def store_calendar_event(
    event_id: str,
    *,
    title: str,
    start: datetime,
    end: datetime,
    calendar: str | None = None,
    location: str | None = None,
    notes: str | None = None,
) -> None:
    eid = str(event_id or "").strip()
    if not eid:
        return
    clean_title = str(title or "").strip() or "Event"
    with _LOCK:
        conn = _connection()
        conn.execute(
            "INSERT INTO hearth_calendar_events "
            "(event_id, title, start_iso, end_iso, calendar, location, notes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(event_id) DO UPDATE SET "
            "title=excluded.title, start_iso=excluded.start_iso, "
            "end_iso=excluded.end_iso, calendar=excluded.calendar, "
            "location=excluded.location, notes=excluded.notes",
            (
                eid,
                clean_title,
                start.isoformat(),
                end.isoformat(),
                calendar,
                location,
                notes,
            ),
        )
        conn.commit()


def delete_calendar_event(event_id: str) -> None:
    eid = str(event_id or "").strip()
    if not eid:
        return
    with _LOCK:
        conn = _connection()
        conn.execute("DELETE FROM hearth_calendar_events WHERE event_id=?", (eid,))
        conn.commit()


def rekey_calendar_event(
    old_event_id: str,
    new_event_id: str,
    *,
    title: str,
    start: datetime,
    end: datetime,
    calendar: str | None = None,
    location: str | None = None,
    notes: str | None = None,
) -> None:
    """Store under new EventKit id and drop the old registry row."""
    old = str(old_event_id or "").strip()
    new = str(new_event_id or "").strip()
    store_calendar_event(
        new or old,
        title=title,
        start=start,
        end=end,
        calendar=calendar,
        location=location,
        notes=notes,
    )
    if old and new and old != new:
        delete_calendar_event(old)


def get_stored_calendar_event(event_id: str) -> StoredCalendarEvent | None:
    eid = str(event_id or "").strip()
    if not eid:
        return None
    with _LOCK:
        conn = _connection()
        row = conn.execute(
            "SELECT title, start_iso, end_iso, calendar, location, notes "
            "FROM hearth_calendar_events WHERE event_id=?",
            (eid,),
        ).fetchone()
    if row is None:
        return None
    return StoredCalendarEvent(
        event_id=eid,
        title=str(row[0]),
        start=datetime.fromisoformat(str(row[1])),
        end=datetime.fromisoformat(str(row[2])),
        calendar=str(row[3]) if row[3] else None,
        location=str(row[4]) if row[4] else None,
        notes=str(row[5]) if row[5] else None,
    )