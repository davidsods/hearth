"""Local SQLite memory: short-term thread context + long-term preference facts."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from hearth_daemon.user_memory_store import init_user_memory_schema, install_user_memory_api

Role = Literal["user", "assistant", "system"]


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass(frozen=True)
class ThreadMessage:
    """One turn stored for a chat thread."""

    role: Role
    content: str
    created_at: str
    id: int | None = None


@dataclass(frozen=True)
class PreferenceFact:
    """A durable preference remembered across restarts."""

    key: str
    value: str
    source: str
    updated_at: str


class MemoryStore:
    """
    SQLite-backed memory for Hearth.

    - ``thread_messages``: recent chat turns per ``chat_id`` (short-term context)
    - ``preferences``: durable key/value preference facts (long-term)
    """

    def __init__(self, db_path: str | Path) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._init_schema()
        install_user_memory_api(self)

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS thread_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_thread_chat_created
                    ON thread_messages (chat_id, created_at, id);

                CREATE TABLE IF NOT EXISTS preferences (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'user',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pending_approvals (
                    chat_id TEXT PRIMARY KEY,
                    action_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            init_user_memory_schema(self._conn)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> MemoryStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # --- Thread context -------------------------------------------------

    def append_message(self, chat_id: str, role: Role, content: str) -> ThreadMessage:
        created = _utc_now()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO thread_messages (chat_id, role, content, created_at) "
                "VALUES (?, ?, ?, ?)",
                (str(chat_id), role, content, created),
            )
            self._conn.commit()
            return ThreadMessage(
                id=int(cur.lastrowid),
                role=role,
                content=content,
                created_at=created,
            )

    def get_recent_messages(self, chat_id: str, *, limit: int = 20) -> list[ThreadMessage]:
        if limit < 1:
            return []
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, role, content, created_at FROM (
                    SELECT id, role, content, created_at
                    FROM thread_messages
                    WHERE chat_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                ) AS recent
                ORDER BY id ASC
                """,
                (str(chat_id), limit),
            ).fetchall()
        return [
            ThreadMessage(
                id=int(row["id"]),
                role=row["role"],  # type: ignore[arg-type]
                content=str(row["content"]),
                created_at=str(row["created_at"]),
            )
            for row in rows
        ]

    def clear_thread(self, chat_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM thread_messages WHERE chat_id = ?",
                (str(chat_id),),
            )
            self._conn.commit()

    # --- Preferences ----------------------------------------------------

    def set_preference(
        self,
        key: str,
        value: str,
        *,
        source: str = "user",
    ) -> PreferenceFact:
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
        fact = PreferenceFact(
            key=cleaned_key,
            value=cleaned_value,
            source=source,
            updated_at=updated,
        )
        if hasattr(self, "sync_preference_to_user_memory"):
            self.sync_preference_to_user_memory(  # type: ignore[attr-defined]
                key=cleaned_key,
                value=cleaned_value,
                topic="preferences",
            )
        return fact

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
                "SELECT key, value, source, updated_at FROM preferences ORDER BY key ASC"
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

    def clear_all_preferences(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM preferences")
            self._conn.commit()

    def delete_preference(self, key: str) -> bool:
        cleaned_key = key.strip().lower().replace(" ", "_")
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM preferences WHERE key = ?",
                (cleaned_key,),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def format_preferences_block(self) -> str:
        prefs = self.list_preferences()
        if not prefs:
            return "(none yet)"
        return "\n".join(f"- {p.key}: {p.value}" for p in prefs)

    # --- Pending approvals (durable so restart doesn't drop a prompt) ---

    def save_pending_approval(
        self,
        chat_id: str,
        action_type: str,
        payload: dict[str, Any],
    ) -> None:
        created = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO pending_approvals (chat_id, action_type, payload_json, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    action_type = excluded.action_type,
                    payload_json = excluded.payload_json,
                    created_at = excluded.created_at
                """,
                (str(chat_id), action_type, json.dumps(payload), created),
            )
            self._conn.commit()

    def get_pending_approval(self, chat_id: str) -> tuple[str, dict[str, Any]] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT action_type, payload_json FROM pending_approvals WHERE chat_id = ?",
                (str(chat_id),),
            ).fetchone()
        if row is None:
            return None
        payload = json.loads(str(row["payload_json"]))
        if not isinstance(payload, dict):
            return None
        return str(row["action_type"]), payload

    def clear_pending_approval(self, chat_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM pending_approvals WHERE chat_id = ?",
                (str(chat_id),),
            )
            self._conn.commit()

    def clear_all_pending_approvals(self) -> None:
        """Drop in-flight approval prompts (eval isolation)."""
        with self._lock:
            self._conn.execute("DELETE FROM pending_approvals")
            self._conn.commit()
