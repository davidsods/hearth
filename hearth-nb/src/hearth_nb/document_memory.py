"""Nb ``hearth.db``: thread documents and durable preferences (stdlib SQLite)."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from hearth_nb.documents.types import StoredDocument
from hearth_nb.store.db import get_hearth_db, resolve_hearth_db_path

logger = logging.getLogger(__name__)

_STORES: dict[str, HearthDbStore] = {}
_STORE_LOCK = threading.Lock()


@dataclass(frozen=True)
class PreferenceFact:
    key: str
    value: str
    source: str
    updated_at: str


@dataclass(frozen=True)
class StoredPhoto:
    chat_id: str
    telegram_message_id: str
    image_block: str
    updated_at: str


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class HearthDbStore:
    """SQLite store for nb ``hearth.db`` (documents + preferences)."""

    def __init__(self, db_path: Path) -> None:
        from hearth_nb.store.db import lookup_hearth_handle, open_hearth_connection

        self.path = db_path.expanduser()
        shared = lookup_hearth_handle(self.path)
        if shared is not None:
            self._conn = shared.conn
            self._lock = shared.lock
            return
        self._conn = open_hearth_connection(self.path)
        self._lock = threading.RLock()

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
        table_payload: dict[str, object] | None = None,
    ) -> None:
        body: dict[str, object] = {"segments": segments}
        if table_payload is not None:
            from hearth_nb.documents.sheets import (
                SpreadsheetStoreError,
                table_from_payload,
                validate_table_for_storage,
            )

            try:
                validate_table_for_storage(table_from_payload(table_payload))
            except ValueError as exc:
                raise SpreadsheetStoreError(
                    "That spreadsheet is too large to read."
                ) from exc
            body["table"] = table_payload
        payload = json.dumps(body, ensure_ascii=False)
        if len(payload) > 1_500_000:
            from hearth_nb.documents.sheets import SpreadsheetStoreError

            raise SpreadsheetStoreError("That spreadsheet is too large to read.")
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
        table = None
        raw_table = payload.get("table")
        if isinstance(raw_table, dict):
            try:
                from hearth_nb.documents.sheets import table_from_payload

                table = table_from_payload(raw_table)
            except Exception:
                logger.warning("Stored document table invalid; continuing without grid")
                table = None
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
            table=table,
        )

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

    def delete_preference(self, key: str) -> bool:
        cleaned_key = key.strip().lower().replace(" ", "_")
        if not cleaned_key:
            return False
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM preferences WHERE key = ?", (cleaned_key,)
            )
            self._conn.commit()
            return cur.rowcount > 0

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

    def upsert_thread_photo(
        self,
        chat_id: str,
        *,
        telegram_message_id: str,
        image_block: str,
    ) -> None:
        cleaned = (image_block or "").strip()
        msg_id = (telegram_message_id or "").strip()
        if not cleaned or not msg_id:
            return
        if len(cleaned) > 500_000:
            logger.warning("thread photo skipped reason=image_block_oversize")
            return
        updated = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO thread_photos (
                    chat_id, telegram_message_id, image_block, updated_at
                )
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    telegram_message_id = excluded.telegram_message_id,
                    image_block = excluded.image_block,
                    updated_at = excluded.updated_at
                """,
                (str(chat_id), msg_id, cleaned, updated),
            )
            self._conn.commit()

    def get_thread_photo(self, chat_id: str) -> StoredPhoto | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT telegram_message_id, image_block, updated_at
                FROM thread_photos WHERE chat_id = ?
                """,
                (str(chat_id),),
            ).fetchone()
        if row is None:
            return None
        block = str(row["image_block"])
        if len(block) > 500_000:
            logger.warning("thread photo skipped reason=stored_image_block_oversize")
            return None
        return StoredPhoto(
            chat_id=str(chat_id),
            telegram_message_id=str(row["telegram_message_id"]),
            image_block=block,
            updated_at=str(row["updated_at"]),
        )

    def format_preferences_block(self) -> str:
        prefs = self.list_preferences()
        if not prefs:
            return "(none yet)"
        return "\n".join(f"- {p.key}: {p.value}" for p in prefs)


# Backward-compatible alias for document pipeline imports.
DocumentMemoryStore = HearthDbStore


def hearth_db_store(data_dir: Path) -> HearthDbStore:
    db_path = resolve_hearth_db_path(data_dir)
    key = str(db_path.expanduser().resolve())
    with _STORE_LOCK:
        store = _STORES.get(key)
        if store is None:
            get_hearth_db(data_dir)
            store = HearthDbStore(db_path)
            _STORES[key] = store
        return store


def document_memory_store(data_dir: Path) -> HearthDbStore:
    return hearth_db_store(data_dir)


def reset_document_memory_stores_for_tests() -> None:
    """Drop cached ``HearthDbStore`` wrappers after test teardown closes handles."""
    with _STORE_LOCK:
        _STORES.clear()