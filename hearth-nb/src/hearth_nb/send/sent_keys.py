"""Durable outbound send idempotency (all backends)."""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

_LOCK = threading.RLock()
_HANDLES: dict[str, sqlite3.Connection] = {}

_SENT_KEYS_TABLE = """
CREATE TABLE IF NOT EXISTS outbound_send_keys (
    idempotency_key TEXT PRIMARY KEY,
    sent_at TEXT NOT NULL
)
"""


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


def try_claim_send_idempotency_key(idempotency_key: str) -> bool:
    """Atomically record a send key; False when this payload was already sent."""
    from datetime import UTC, datetime

    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    with _LOCK:
        conn = _connection()
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO outbound_send_keys (idempotency_key, sent_at) VALUES (?, ?)",
                (idempotency_key, stamp),
            )
            conn.commit()
            return cur.rowcount == 1
        except sqlite3.Error:
            conn.rollback()
            raise


def reset_sent_keys_for_tests() -> None:
    with _LOCK:
        for conn in _HANDLES.values():
            with conn:
                conn.execute("DELETE FROM outbound_send_keys")
        _HANDLES.clear()