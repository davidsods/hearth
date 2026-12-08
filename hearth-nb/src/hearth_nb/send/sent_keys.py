"""Durable outbound send idempotency (all backends)."""

from __future__ import annotations

import os
import sqlite3
import threading
from enum import Enum
from pathlib import Path

_LOCK = threading.RLock()
_HANDLES: dict[str, sqlite3.Connection] = {}

_SENT_KEYS_TABLE = """
CREATE TABLE IF NOT EXISTS outbound_send_keys (
    idempotency_key TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    sent_at TEXT NOT NULL
)
"""

_STATUS_PENDING = "pending"
_STATUS_SENT = "sent"


class SendIdempotencyBegin(str, Enum):
    OK = "ok"
    DUPLICATE = "duplicate"
    IN_FLIGHT = "in_flight"


def _sent_keys_db_path() -> Path:
    data = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
    return data / "nb" / "outbound-sent-keys.db"


def _connection() -> sqlite3.Connection:
    path = _sent_keys_db_path()
    key = str(path.expanduser().resolve())
    with _LOCK:
        existing = _HANDLES.get(key)
        if existing is not None:
            return existing
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), check_same_thread=False, timeout=5.0)
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute(_SENT_KEYS_TABLE)
        conn.commit()
        _HANDLES[key] = conn
        return conn


def begin_send_idempotency(idempotency_key: str) -> SendIdempotencyBegin:
    """Reserve a send key before delivery. DUPLICATE when already delivered successfully.

    IN_FLIGHT when a pending reservation exists (ambiguous crash/timeout — at-most-once).
    """
    from datetime import UTC, datetime

    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    with _LOCK:
        conn = _connection()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT status FROM outbound_send_keys WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO outbound_send_keys (idempotency_key, status, sent_at) VALUES (?, ?, ?)",
                    (idempotency_key, _STATUS_PENDING, stamp),
                )
                conn.commit()
                return SendIdempotencyBegin.OK
            status = str(row[0])
            conn.commit()
            if status == _STATUS_SENT:
                return SendIdempotencyBegin.DUPLICATE
            return SendIdempotencyBegin.IN_FLIGHT
        except sqlite3.Error:
            conn.rollback()
            raise


def confirm_send_idempotency(idempotency_key: str) -> None:
    """Mark a pending reservation as successfully sent."""
    from datetime import UTC, datetime

    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    with _LOCK:
        conn = _connection()
        conn.execute(
            "UPDATE outbound_send_keys SET status=?, sent_at=? "
            "WHERE idempotency_key=? AND status=?",
            (_STATUS_SENT, stamp, idempotency_key, _STATUS_PENDING),
        )
        conn.commit()


def release_send_idempotency(idempotency_key: str) -> None:
    """Drop a pending reservation after a definitive send failure so the user can retry."""
    with _LOCK:
        conn = _connection()
        conn.execute(
            "DELETE FROM outbound_send_keys WHERE idempotency_key=? AND status=?",
            (idempotency_key, _STATUS_PENDING),
        )
        conn.commit()


def reset_sent_keys_for_tests() -> None:
    with _LOCK:
        for conn in _HANDLES.values():
            with conn:
                conn.execute("DELETE FROM outbound_send_keys")
        _HANDLES.clear()