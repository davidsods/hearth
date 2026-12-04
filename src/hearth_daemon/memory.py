"""Local SQLite memory: short-term thread context + long-term preference facts."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from hearth_daemon.documents.types import StoredDocument
from hearth_daemon.notebook_store import init_notebook_schema

logger = logging.getLogger(__name__)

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
class ThreadSummary:
    """One stored recap for a chat thread (older turns replaced in the model context)."""

    chat_id: str
    summary: str
    covered_through_message_id: int
    summarized_count: int
    source_fingerprint: str
    token_estimate: int
    summarizer_temperature: float
    updated_at: str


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

                CREATE TABLE IF NOT EXISTS thread_documents (
                    chat_id TEXT PRIMARY KEY,
                    file_key TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    body_json TEXT NOT NULL,
                    chars_total INTEGER NOT NULL,
                    pages_total INTEGER NOT NULL,
                    last_segment_start INTEGER NOT NULL DEFAULT 0,
                    last_segment_end INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS thread_summaries (
                    chat_id TEXT PRIMARY KEY,
                    summary TEXT NOT NULL,
                    covered_through_message_id INTEGER NOT NULL,
                    summarized_count INTEGER NOT NULL,
                    source_fingerprint TEXT NOT NULL,
                    token_estimate INTEGER NOT NULL,
                    summarizer_temperature REAL NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            init_notebook_schema(self._conn)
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
            self._conn.execute(
                "DELETE FROM thread_documents WHERE chat_id = ?",
                (str(chat_id),),
            )
            self._conn.execute(
                "DELETE FROM thread_summaries WHERE chat_id = ?",
                (str(chat_id),),
            )
            self._conn.commit()

    def upsert_thread_document(
        self,
        chat_id: str,
        *,
        file_key: str,
        filename: str,
        kind: str,
        segments: list[str],
        chars_total: int,
        pages_total: int,
    ) -> None:
        """Replace the one stored document for this chat. Does not insert a second row."""
        payload = json.dumps({"segments": segments}, ensure_ascii=False)
        updated = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO thread_documents (
                    chat_id, file_key, filename, kind, body_json, chars_total,
                    pages_total, last_segment_start, last_segment_end, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    file_key = excluded.file_key,
                    filename = excluded.filename,
                    kind = excluded.kind,
                    body_json = excluded.body_json,
                    chars_total = excluded.chars_total,
                    pages_total = excluded.pages_total,
                    last_segment_start = 0,
                    last_segment_end = 0,
                    updated_at = excluded.updated_at
                """,
                (
                    str(chat_id),
                    file_key,
                    filename,
                    kind,
                    payload,
                    int(chars_total),
                    int(pages_total),
                    updated,
                ),
            )
            self._conn.commit()

    def update_thread_document_window(self, chat_id: str, start: int, end: int) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE thread_documents
                SET last_segment_start = ?, last_segment_end = ?, updated_at = ?
                WHERE chat_id = ?
                """,
                (int(start), int(end), _utc_now(), str(chat_id)),
            )
            self._conn.commit()

    def get_thread_document(self, chat_id: str) -> StoredDocument | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT file_key, filename, kind, body_json, chars_total, pages_total,
                       last_segment_start, last_segment_end
                FROM thread_documents WHERE chat_id = ?
                """,
                (str(chat_id),),
            ).fetchone()
        if row is None:
            return None
        body = str(row["body_json"])
        if len(body) > 1_500_000:
            logger.warning("Stored document skipped reason=stored_document_oversize")
            return None
        try:
            payload = json.loads(body)
            raw_segments = payload["segments"]
        except (json.JSONDecodeError, KeyError, TypeError):
            logger.warning("Stored document skipped reason=stored_document_invalid")
            return None
        if not isinstance(raw_segments, list) or not all(isinstance(part, str) for part in raw_segments):
            logger.warning("Stored document skipped reason=stored_document_invalid")
            return None
        return StoredDocument(
            chat_id=str(chat_id),
            file_key=str(row["file_key"]),
            filename=str(row["filename"]),
            kind=str(row["kind"]),
            segments=tuple(raw_segments),
            chars_total=int(row["chars_total"]),
            pages_total=int(row["pages_total"]),
            last_segment_start=int(row["last_segment_start"]),
            last_segment_end=int(row["last_segment_end"]),
        )

    def thread_document_count(self, chat_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM thread_documents WHERE chat_id = ?",
                (str(chat_id),),
            ).fetchone()
        return int(row["n"] if row is not None else 0)

    def get_thread_summary(self, chat_id: str) -> ThreadSummary | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT chat_id, summary, covered_through_message_id, summarized_count,
                       source_fingerprint, token_estimate, summarizer_temperature, updated_at
                FROM thread_summaries WHERE chat_id = ?
                """,
                (str(chat_id),),
            ).fetchone()
        if row is None:
            return None
        return ThreadSummary(
            chat_id=str(row["chat_id"]),
            summary=str(row["summary"]),
            covered_through_message_id=int(row["covered_through_message_id"]),
            summarized_count=int(row["summarized_count"]),
            source_fingerprint=str(row["source_fingerprint"]),
            token_estimate=int(row["token_estimate"]),
            summarizer_temperature=float(row["summarizer_temperature"]),
            updated_at=str(row["updated_at"]),
        )

    def upsert_thread_summary(
        self,
        chat_id: str,
        summary: str,
        *,
        covered_through_message_id: int,
        summarized_count: int,
        source_fingerprint: str,
        token_estimate: int,
        summarizer_temperature: float,
    ) -> ThreadSummary:
        """Insert or replace the single summary row for this thread.

        Same fingerprint and summary text leaves the existing row untouched
        (no duplicate row, ``updated_at`` unchanged).
        """
        existing = self.get_thread_summary(chat_id)
        if (
            existing is not None
            and existing.summary == summary
            and existing.covered_through_message_id == covered_through_message_id
            and existing.summarized_count == summarized_count
            and existing.source_fingerprint == source_fingerprint
        ):
            return existing
        updated = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO thread_summaries (
                    chat_id, summary, covered_through_message_id, summarized_count,
                    source_fingerprint, token_estimate, summarizer_temperature, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    summary = excluded.summary,
                    covered_through_message_id = excluded.covered_through_message_id,
                    summarized_count = excluded.summarized_count,
                    source_fingerprint = excluded.source_fingerprint,
                    token_estimate = excluded.token_estimate,
                    summarizer_temperature = excluded.summarizer_temperature,
                    updated_at = excluded.updated_at
                """,
                (
                    str(chat_id),
                    summary,
                    covered_through_message_id,
                    summarized_count,
                    source_fingerprint,
                    token_estimate,
                    summarizer_temperature,
                    updated,
                ),
            )
            self._conn.commit()
        stored = self.get_thread_summary(chat_id)
        assert stored is not None
        return stored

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
        return PreferenceFact(
            key=cleaned_key,
            value=cleaned_value,
            source=source,
            updated_at=updated,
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
