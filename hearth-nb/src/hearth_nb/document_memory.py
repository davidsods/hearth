"""Nb ``hearth.db``: thread documents and durable preferences (stdlib SQLite)."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cached_property
from itertools import count
from pathlib import Path
from time import monotonic

from hearth_nb import connection_scopes
from hearth_nb.documents.draft import source_drafting_enabled
from hearth_nb.documents.types import StoredDocument
from hearth_nb.keychain.security_framework import STORAGE_KEY_ITEM, SecurityFrameworkBackend
from hearth_nb.secret_redaction import redact_credentials
from hearth_nb.storage_crypto import StorageCrypto, StorageCryptoError
from hearth_nb.store.db import get_hearth_db, resolve_hearth_db_path

logger = logging.getLogger(__name__)

_STORES: dict[str, HearthDbStore] = {}
_STORE_LOCK = threading.Lock()
_UPLOAD_LOCK = threading.Lock()
_UPLOADS: dict[tuple[Path, str, str], tuple[float, str, str, str]] = {}
_UPLOAD_IDS = count(1)
_UPLOAD_TIMER: threading.Timer | None = None
_DRAFT_UPLOAD_TTL_S = 3600
_DRAFT_UPLOAD_MAX = 64


def prune_draft_uploads(*, clear: bool = False) -> None:
    global _UPLOAD_TIMER
    with _UPLOAD_LOCK:
        if threading.current_thread() is _UPLOAD_TIMER:
            _UPLOAD_TIMER = None
        now = monotonic()
        if clear or not source_drafting_enabled():
            _UPLOADS.clear()
            if _UPLOAD_TIMER:
                _UPLOAD_TIMER.cancel()
                _UPLOAD_TIMER = None
        while _UPLOADS and next(iter(_UPLOADS.values()))[0] <= now:
            del _UPLOADS[next(iter(_UPLOADS))]
        if _UPLOADS and _UPLOAD_TIMER is None:
            _UPLOAD_TIMER = threading.Timer(next(iter(_UPLOADS.values()))[0] - now, prune_draft_uploads)
            _UPLOAD_TIMER.daemon = True
            _UPLOAD_TIMER.start()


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


# Keep this opt-in disabled by default until data export can read sealed preferences.
PREFERENCE_ENCRYPTION_ENV = "HEARTH_MEMORY_ENCRYPTION_ENABLED"
_PREFERENCE_SEAL = "preferences_sealed_v1"
_SEAL_PROOF = b"Hearth preferences v1"


class _ExistingStorageKey(SecurityFrameworkBackend):
    @cached_property
    def _storage_key(self) -> bytes | None:
        return super().get(*STORAGE_KEY_ITEM)

    def get(self, service: str, account: str) -> bytes | None:
        return self._storage_key if (service, account) == STORAGE_KEY_ITEM else super().get(service, account)

    def add_storage_key(self, value: bytes) -> None:
        # StorageCrypto.seal normally provisions a key. Once sealed, losing the
        # original key must never result in provisioning a replacement.
        raise StorageCryptoError("The Hearth storage key is missing from macOS Keychain.")


class PreferenceStore:
    """Own preference values on a Hearth database connection shared with other stores."""

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock) -> None:
        self._conn = conn
        self._lock = lock

    def _seal_proof(self, *, allow_legacy: bool = False) -> bytes | None:
        try:
            row = self._conn.execute(
                "SELECT value FROM storage_meta WHERE key = ?", (_PREFERENCE_SEAL,)
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if not allow_legacy or str(exc) != "no such table: storage_meta":
                raise
            # Migration 4 introduced storage_meta. Older backups have plaintext preferences.
            version = self._conn.execute("SELECT MAX(version) FROM hearth_schema_version").fetchone()[0]
            if version is not None and 1 <= version < 4:
                return None
            raise
        return None if row is None else row[0]

    @contextmanager
    def _preferences(self, *, write: bool = False) -> Iterator[StorageCrypto | None]:
        with self._lock:
            enabled = os.environ.get(PREFERENCE_ENCRYPTION_ENV, "").strip().lower() in {
                "1", "true", "yes", "on",
            }
            if enabled and self._seal_proof() is None:
                self._migrate_preferences()
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                proof = self._seal_proof(allow_legacy=not enabled)
                yield self._verified_crypto(proof) if proof is not None else None

    @staticmethod
    def _verified_crypto(proof: bytes) -> StorageCrypto:
        crypto = StorageCrypto(_ExistingStorageKey())
        if not isinstance(proof, bytes) or crypto.open(proof) != _SEAL_PROOF:
            raise StorageCryptoError("Hearth could not verify the sealed preference store.")
        return crypto

    def _migrate_preferences(self) -> None:
        db = self._conn
        journal_mode = db.execute("PRAGMA journal_mode").fetchone()[0]
        failure = "Hearth couldn't encrypt your preferences."
        originals_readable = True
        try:
            # Keep other connections out until the converted file is verified or restored.
            db.execute("PRAGMA locking_mode = EXCLUSIVE")
            if db.execute("PRAGMA journal_mode = TRUNCATE").fetchone()[0] != "truncate":
                raise sqlite3.OperationalError("Could not leave WAL mode")
            with db:
                db.execute("BEGIN EXCLUSIVE")
                if self._seal_proof() is not None:
                    return
            path = Path(db.execute("PRAGMA database_list").fetchone()[2])
            with closing(sqlite3.connect(":memory:")) as original, closing(sqlite3.connect(":memory:")) as sealed:
                db.backup(original)
                original.backup(sealed)
                sealed.execute("PRAGMA foreign_keys = ON")
                sealed.execute("PRAGMA secure_delete = ON")
                with sealed:
                    rows = sealed.execute("SELECT key, value FROM preferences ORDER BY key").fetchall()
                    if any(not isinstance(value, str) for _, value in rows):
                        raise StorageCryptoError("Hearth found an invalid legacy preference.")
                    proof = StorageCrypto().seal(_SEAL_PROOF)
                    crypto = self._verified_crypto(proof)
                    sealed.executemany(
                        "UPDATE preferences SET value = ? WHERE key = ?",
                        ((self._encode(value, crypto), key) for key, value in rows),
                    )
                    sealed.execute("INSERT INTO storage_meta VALUES (?, ?)", (_PREFERENCE_SEAL, proof))
                # SQLite rebuilds from live rows, dropping history whose values are no longer known.
                failure = "Hearth couldn't verify that old preference data was removed."
                sealed.execute("VACUUM")
                if sealed.execute("PRAGMA freelist_count").fetchone()[0] or not hasattr(sealed, "serialize"):
                    raise StorageCryptoError(failure)
                expected = sealed.serialize()
                sealed.backup(db)
                try:
                    self._verify_scrub(path, expected)
                except (OSError, StorageCryptoError):
                    try:
                        original.backup(db)
                    except sqlite3.Error:
                        originals_readable = False
                        failure = "Hearth couldn't restore your original preferences after the scrub check failed."
                        raise
                    raise
        except (OSError, sqlite3.Error, StorageCryptoError, UnicodeError):
            if originals_readable:
                failure += " Your original preferences are still readable with preference encryption turned off."
            raise StorageCryptoError(failure) from None
        finally:
            db.execute("PRAGMA locking_mode = NORMAL")
            try:
                db.execute(f"PRAGMA journal_mode = {journal_mode}").fetchone()
            except sqlite3.Error:
                logger.warning("Hearth could not restore the previous database journal mode.")

    @staticmethod
    def _verify_scrub(path: Path, expected: bytes) -> None:
        actual = path.read_bytes()
        wal = path.with_name(path.name + "-wal")

        def pages(image: bytes) -> tuple[memoryview, ...]:
            # Backup updates the change counter, schema cookie, and writer version fields.
            view = memoryview(image)
            return view[:24], view[28:40], view[44:92], view[100:]

        if pages(actual) != pages(expected) or (wal.exists() and wal.stat().st_size):
            raise StorageCryptoError("Hearth could not verify the preference scrub.")

    @staticmethod
    def _encode(value: str, crypto: StorageCrypto | None) -> str | bytes:
        return value if crypto is None else crypto.seal(value.encode("utf-8"))

    @staticmethod
    def _fact(row: sqlite3.Row, crypto: StorageCrypto | None) -> PreferenceFact:
        value = row["value"]
        if crypto is not None:
            if not isinstance(value, bytes):
                raise StorageCryptoError("Hearth found an unsealed value in the sealed preference store.")
            try:
                value = crypto.open(value).decode("utf-8")
            except UnicodeError:
                raise StorageCryptoError("Hearth could not read a sealed preference.") from None
        elif not isinstance(value, str):
            raise StorageCryptoError("Hearth could not verify the sealed preference store.")
        return PreferenceFact(str(row["key"]), value, str(row["source"]), str(row["updated_at"]))

    def correct_preference(self, key: str, value: str) -> bool:
        with self._preferences(write=True) as crypto:
            cur = self._conn.execute(
                "UPDATE preferences SET value = ?, source = 'user', updated_at = ? WHERE key = ?",
                (self._encode(value, crypto), _utc_now(), key),
            )
            return cur.rowcount > 0

    def delete_preference(self, key: str) -> bool:
        cleaned_key = key.strip().lower().replace(" ", "_")
        if not cleaned_key:
            return False
        with self._preferences(write=True):
            cur = self._conn.execute("DELETE FROM preferences WHERE key = ?", (cleaned_key,))
            return cur.rowcount > 0

    def list_preferences(self) -> list[PreferenceFact]:
        with self._preferences() as crypto:
            rows = self._conn.execute(
                "SELECT key, value, source, updated_at FROM preferences ORDER BY key ASC"
            )
            return [self._fact(row, crypto) for row in rows]


class HearthDbStore(PreferenceStore):
    """SQLite store for nb ``hearth.db`` (documents + preferences)."""

    def __init__(self, db_path: Path) -> None:
        from hearth_nb.store.db import lookup_hearth_handle, open_hearth_connection

        self.path = db_path.expanduser()
        open_hearth_connection(self.path)
        shared = lookup_hearth_handle(self.path)
        assert shared is not None
        super().__init__(shared.conn, shared.lock)
        with self._lock:
            if self._conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'draft_uploads'").fetchone():
                secure_delete = self._conn.execute("PRAGMA secure_delete").fetchone()[0]
                self._conn.execute("PRAGMA secure_delete = ON")
                try:
                    self._conn.execute("DROP TABLE IF EXISTS draft_uploads")
                finally:
                    self._conn.execute(f"PRAGMA secure_delete = {secure_delete}")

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
        local_source: Path | None = None,
    ) -> None:
        body: dict[str, object] = {"segments": segments}
        if local_source is not None:
            body["local_source"] = str(local_source)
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
        with _UPLOAD_LOCK:
            if source_drafting_enabled() and not file_key.startswith("localfile-"):
                key = (self.path, str(chat_id), file_key)
                name = redact_credentials(filename)
                label = f'{json.dumps(name, ensure_ascii=False)} (upload {next(_UPLOAD_IDS)}, {updated[:19]} UTC)'
                _UPLOADS.pop(key, None)
                _UPLOADS[key] = (monotonic() + _DRAFT_UPLOAD_TTL_S, name, label,
                                 redact_credentials("\n".join(segments)))
                chat_keys = [k for k in _UPLOADS if k[:2] == key[:2]]
                for old in chat_keys[:-20]:
                    del _UPLOADS[old]
                if len(_UPLOADS) > _DRAFT_UPLOAD_MAX:
                    del _UPLOADS[next(iter(_UPLOADS))]
        prune_draft_uploads()

    def find_draft_uploads(self, chat_id: str, name: str) -> list[tuple[str, str]]:
        prune_draft_uploads()
        with _UPLOAD_LOCK:
            return [(label, text) for (path, chat, _), (expiry, filename, label, text) in _UPLOADS.items()
                    if (path, chat) == (self.path, str(chat_id)) and expiry > monotonic()
                    and name.casefold() in (filename.casefold(), label.casefold())]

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
        if connection_scopes.enabled() and str(row["file_key"]).startswith("localfile-"):
            source = payload.get("local_source")
            if not isinstance(source, str) or not connection_scopes.permits(Path(source)):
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
        fact = self._write_preference(key, value, source=source, replace=True)
        assert fact is not None
        return fact

    def insert_preference(self, key: str, value: str, *, source: str = "user") -> PreferenceFact | None:
        """Save a new preference without changing an existing row."""
        return self._write_preference(key, value, source=source, replace=False)

    def _write_preference(
        self, key: str, value: str, *, source: str, replace: bool
    ) -> PreferenceFact | None:
        cleaned_key = key.strip().lower().replace(" ", "_")
        if not cleaned_key:
            raise ValueError("Preference key must not be empty")
        cleaned_value = value.strip()
        if not cleaned_value:
            raise ValueError("Preference value must not be empty")
        updated = _utc_now()
        on_conflict = (
            "DO UPDATE SET value = excluded.value, source = excluded.source, updated_at = excluded.updated_at"
            if replace else "DO NOTHING"
        )
        with self._preferences(write=True) as crypto:
            cursor = self._conn.execute(
                f"""
                INSERT INTO preferences (key, value, source, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) {on_conflict}
                """,
                (cleaned_key, self._encode(cleaned_value, crypto), source, updated),
            )
        if cursor.rowcount == 0 and not replace:
            return None
        return PreferenceFact(
            key=cleaned_key, value=cleaned_value, source=source, updated_at=updated
        )

    def get_preference(self, key: str) -> PreferenceFact | None:
        cleaned_key = key.strip().lower().replace(" ", "_")
        with self._preferences() as crypto:
            row = self._conn.execute(
                "SELECT key, value, source, updated_at FROM preferences WHERE key = ?",
                (cleaned_key,),
            ).fetchone()
            return self._fact(row, crypto) if row is not None else None

    def upsert_thread_photo(
        self,
        chat_id: str,
        *,
        telegram_message_id: str,
        image_block: str,
        ordered: bool = False,
        replace_block: str | None = None,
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
                WHERE NOT ? OR CAST(excluded.telegram_message_id AS INTEGER) >
                    CAST(thread_photos.telegram_message_id AS INTEGER)
                    OR (excluded.telegram_message_id = thread_photos.telegram_message_id
                        AND thread_photos.image_block = ?)
                """,
                (str(chat_id), msg_id, cleaned, updated, ordered, replace_block),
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
    prune_draft_uploads(clear=True)
