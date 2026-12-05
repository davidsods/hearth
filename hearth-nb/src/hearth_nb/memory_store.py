"""Durable preference facts in SQLite (stdlib only; schema matches hearth_daemon preferences table)."""

from __future__ import annotations

import contextvars
import os
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings

_STORES: dict[str, PreferenceMemoryStore] = {}
_STORE_LOCK = threading.Lock()
_TURN_MEMORY: contextvars.ContextVar[PreferenceMemoryStore | None] = contextvars.ContextVar(
    "hearth_nb_turn_preference_memory",
    default=None,
)


def bind_turn_preference_memory(
    store: PreferenceMemoryStore,
) -> contextvars.Token[PreferenceMemoryStore | None]:
    return _TURN_MEMORY.set(store)


def turn_preference_memory() -> PreferenceMemoryStore | None:
    return _TURN_MEMORY.get()


def reset_turn_preference_memory(token: contextvars.Token[PreferenceMemoryStore | None]) -> None:
    _TURN_MEMORY.reset(token)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass(frozen=True)
class PreferenceFact:
    key: str
    value: str
    source: str
    updated_at: str


class PreferenceMemoryStore:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.path = db_path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS preferences (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'user',
                    updated_at TEXT NOT NULL
                )
                """
            )
            self._conn.commit()

    def set_preference(self, key: str, value: str, *, source: str = "user") -> PreferenceFact:
        cleaned_key = key.strip().lower().replace(" ", "_")
        if not cleaned_key:
            raise ValueError("Preference key must not be empty")
        cleaned_value = value.strip()
        if not cleaned_value:
            raise ValueError("Preference value must not be empty")
        updated = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO preferences (key, value, source, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (cleaned_key, cleaned_value, source, updated),
            )
            self._conn.commit()
        return PreferenceFact(
            key=cleaned_key, value=cleaned_value, source=source, updated_at=updated
        )

    def get_preference(self, key: str) -> PreferenceFact | None:
        cleaned_key = key.strip().lower().replace(" ", "_")
        with self._lock:
            row = self._conn.execute(
                "SELECT key, value, source, updated_at FROM preferences WHERE key = ?",
                (cleaned_key,),
            ).fetchone()
        if row is None:
            return None
        return PreferenceFact(
            key=str(row["key"]),
            value=str(row["value"]),
            source=str(row["source"]),
            updated_at=str(row["updated_at"]),
        )

    def list_preferences(self) -> list[PreferenceFact]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, value, source, updated_at FROM preferences ORDER BY key"
            ).fetchall()
        return [
            PreferenceFact(
                key=str(row["key"]),
                value=str(row["value"]),
                source=str(row["source"]),
                updated_at=str(row["updated_at"]),
            )
            for row in rows
        ]


def resolve_hearth_db_path(settings: HearthSettings) -> Path:
    override = os.environ.get("HEARTH_HEARTH_DB", "").strip()
    if override:
        return Path(override).expanduser()
    return settings.data_dir / "nb" / "hearth.db"


def preference_memory_store(settings: HearthSettings) -> PreferenceMemoryStore:
    path = resolve_hearth_db_path(settings)
    key = str(path.resolve())
    with _STORE_LOCK:
        store = _STORES.get(key)
        if store is None:
            store = PreferenceMemoryStore(path)
            _STORES[key] = store
        return store