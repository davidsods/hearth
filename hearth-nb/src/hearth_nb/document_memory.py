"""Per-chat stored document excerpts (``hearth_daemon.memory`` thread_documents subset)."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from hearth_nb.documents.types import StoredDocument

logger = logging.getLogger(__name__)

_STORES: dict[str, DocumentMemoryStore] = {}
_STORE_LOCK = threading.Lock()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class DocumentMemoryStore:
    """SQLite store for one extracted document per chat."""

    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute(
                """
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
                )
                """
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
        if not isinstance(raw_segments, list) or not all(
            isinstance(part, str) for part in raw_segments
        ):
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


def document_memory_store(data_dir: Path) -> DocumentMemoryStore:
    db_path = Path(data_dir) / "nb" / "hearth.db"
    key = str(db_path.resolve())
    with _STORE_LOCK:
        store = _STORES.get(key)
        if store is None:
            store = DocumentMemoryStore(db_path)
            _STORES[key] = store
        return store