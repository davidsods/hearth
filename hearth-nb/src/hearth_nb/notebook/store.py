"""Notes, people, and past-conversation search inside nb ``hearth.db``.

Ported from ``hearth_daemon.notebook_store`` (frozen daemon tree) for HEA-149.
Schema and behavior stay aligned with eval ``HearthBehaviorCheck`` notebook rules.

Reuse decision (HEA-75 / HEA-76 / HEA-78): full-text search is SQLite FTS5
through the stdlib ``sqlite3`` module (SQLite is public domain; already linked
by CPython). Notes apps, personal CRMs, mem0, Letta, Graphiti, and sqlite-vec
were rejected: they open a second database, add model tools, or need a vector
or graph store. See the PR body for the libraries checked.

Tables are additive (``CREATE TABLE IF NOT EXISTS``) so they share the file
HEA-41's ``user_memories`` uses, without copying that store. Schema init is
idempotent and safe to run before or after that code.

Callers hold no extra process. This module never logs note bodies, person
facts, phone numbers, or message text.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from hearth_nb.documents.draft import source_drafting_enabled
from hearth_nb.flags import flag_env_value
from hearth_nb.memory.knowledge_crawl import contacts_memory_access

if TYPE_CHECKING:
    from hearth_nb.notebook.backend import NotebookBackend

logger = logging.getLogger(__name__)

# Deterministic handlers do not call the model. Recorded in case a tool path
# is ever added (HEA-66): one fixed temperature, not a per-call guess.
NOTEBOOK_TOOL_TEMPERATURE = 0.0

_SECRET = re.compile(
    r"(?i)("
    r"password\s*is|my password|pin\s*is|\bcvv\b|card number|"
    r"\b\d{4}[\s-]?\d{4}[\s-]?\d{4}[\s-]?\d{4}\b"
    r")"
)

REFUSE_SECRET = "I can't store passwords or card numbers."

_FTS_STOP = frozenset(
    {
        "the",
        "and",
        "for",
        "what",
        "when",
        "did",
        "you",
        "your",
        "that",
        "this",
        "with",
        "have",
        "about",
        "tell",
        "told",
        "said",
        "say",
        "from",
        "into",
        "just",
    }
)

_note_write_should_fail = False


def set_note_write_failure_for_eval(enabled: bool) -> None:
    """Eval-only: the next note write fails without inserting a row."""
    global _note_write_should_fail
    _note_write_should_fail = bool(enabled)


def note_write_failure_armed() -> bool:
    return _note_write_should_fail


def contains_secret(text: str) -> bool:
    return bool(_SECRET.search(text or ""))


def normalize_body(text: str) -> str:
    return " ".join((text or "").strip().split())


def _stored_note_body(body: str, cleaned: str) -> str:
    # Keep a named note's heading while retaining the existing normalized search key.
    if source_drafting_enabled():
        return "\n".join(filter(None, map(normalize_body, body.splitlines())))[:len(cleaned)]
    return cleaned


def local_date_label(created_at: str) -> str:
    """Calendar date in the machine's local timezone (ISO ``YYYY-MM-DD``)."""
    raw = (created_at or "").strip()
    if not raw:
        return ""
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return raw[:10]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().date().isoformat()


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _tokens(text: str) -> list[str]:
    words = re.findall(r"[0-9A-Za-z]{3,}", (text or "").lower())
    out: list[str] = []
    for word in words:
        if word in _FTS_STOP or word in out:
            continue
        out.append(word)
        if len(out) >= 8:
            break
    return out


def _fts_or(tokens: list[str]) -> str:
    return " OR ".join(f'"{token}"' for token in tokens)


@dataclass(frozen=True)
class Note:
    id: int
    body: str
    body_norm: str
    source_message_id: int | None
    source_chat_id: str | None
    status: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Person:
    id: int
    name: str
    name_norm: str
    relationship: str | None
    how_you_know: str | None
    preferences: str | None
    phone: str | None
    address: str | None
    source_message_id: int | None
    source_chat_id: str | None
    status: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class ConversationHit:
    id: int
    chat_id: str
    role: str
    content: str
    created_at: str
    kind: str = "message"  # message | summary


@dataclass(frozen=True)
class PendingContact:
    chat_id: str
    kind: str
    person_name: str
    value: str
    source_message_id: int | None


_NOTEBOOK_BASE_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS notes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        body TEXT NOT NULL,
        body_norm TEXT NOT NULL,
        source_message_id INTEGER,
        source_chat_id TEXT,
        status TEXT NOT NULL DEFAULT 'active'
            CHECK (status IN ('active', 'deleted')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_notes_active_norm
        ON notes (status, body_norm)
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
        body,
        content='notes',
        content_rowid='id',
        tokenize='porter unicode61'
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS notes_ai AFTER INSERT ON notes
    WHEN new.status = 'active' BEGIN
        INSERT INTO notes_fts(rowid, body) VALUES (new.id, new.body);
    END
    """,
    "DROP TRIGGER IF EXISTS notes_ad",
    """
    CREATE TRIGGER notes_ad AFTER DELETE ON notes BEGIN
        INSERT INTO notes_fts(notes_fts, rowid, body)
        SELECT 'delete', old.id, old.body WHERE old.status = 'active';
    END
    """,
    "DROP TRIGGER IF EXISTS notes_au",
    """
    CREATE TRIGGER notes_au AFTER UPDATE ON notes BEGIN
        INSERT INTO notes_fts(notes_fts, rowid, body)
        SELECT 'delete', old.id, old.body WHERE old.status = 'active';
        INSERT INTO notes_fts(rowid, body)
        SELECT new.id, new.body WHERE new.status = 'active';
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS people (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        name_norm TEXT NOT NULL,
        relationship TEXT,
        how_you_know TEXT,
        preferences TEXT,
        phone TEXT,
        address TEXT,
        source_message_id INTEGER,
        source_chat_id TEXT,
        status TEXT NOT NULL DEFAULT 'active'
            CHECK (status IN ('active', 'deleted')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_people_rel
        ON people (relationship, status)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_people_active_name
        ON people (name_norm) WHERE status = 'active'
    """,
    """
    CREATE TABLE IF NOT EXISTS pending_notebook_confirmations (
        chat_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('phone', 'address')),
        person_name TEXT NOT NULL,
        value TEXT NOT NULL,
        source_message_id INTEGER,
        created_at TEXT NOT NULL
    )
    """,
)

_THREAD_MESSAGES_FTS_STATEMENTS: tuple[str, ...] = (
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS thread_messages_fts USING fts5(
        content,
        chat_id UNINDEXED,
        content='thread_messages',
        content_rowid='id',
        tokenize='porter unicode61'
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS thread_messages_ai
    AFTER INSERT ON thread_messages BEGIN
        INSERT INTO thread_messages_fts(rowid, content, chat_id)
        VALUES (new.id, new.content, new.chat_id);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS thread_messages_ad
    AFTER DELETE ON thread_messages BEGIN
        INSERT INTO thread_messages_fts(thread_messages_fts, rowid, content, chat_id)
        VALUES ('delete', old.id, old.content, old.chat_id);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS thread_messages_au
    AFTER UPDATE ON thread_messages BEGIN
        INSERT INTO thread_messages_fts(thread_messages_fts, rowid, content, chat_id)
        VALUES ('delete', old.id, old.content, old.chat_id);
        INSERT INTO thread_messages_fts(rowid, content, chat_id)
        VALUES (new.id, new.content, new.chat_id);
    END
    """,
)


def init_notebook_schema(conn: sqlite3.Connection) -> None:
    """Create notes, people, conversation FTS, and confirmation rows.

    Caller must already hold the store lock (``MemoryStore._init_schema``).
    """
    from hearth_nb.store.sql_batch import execute_sql_statements

    execute_sql_statements(conn, _NOTEBOOK_BASE_STATEMENTS)
    init_people_scope(conn)
    if not any(col[1] == "revision" for col in conn.execute("PRAGMA table_info(notes)")):
        try:
            conn.execute("ALTER TABLE notes ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError as exc:
            if str(exc) != "duplicate column name: revision":
                raise
    has_thread = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='thread_messages' LIMIT 1"
    ).fetchone()
    if not has_thread:
        return
    execute_sql_statements(conn, _THREAD_MESSAGES_FTS_STATEMENTS)
    _rebuild_thread_fts_if_needed(conn)


def init_people_scope(conn: sqlite3.Connection) -> None:
    if any(col[1] == "contacts_only" for col in conn.execute("PRAGMA table_info(people)")):
        return
    conn.execute("SAVEPOINT people_scope")
    try:
        conn.execute("ALTER TABLE people ADD COLUMN contacts_only INTEGER NOT NULL DEFAULT 0 CHECK (contacts_only IN (0, 1))")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_contacts_people'").fetchone():
            conn.execute("UPDATE people SET contacts_only=1 WHERE id IN (SELECT person_id FROM knowledge_contacts_people)")
            conn.execute("DROP TABLE knowledge_contacts_people")
        conn.execute("DROP INDEX idx_people_active_name")
        conn.execute("CREATE UNIQUE INDEX idx_people_active_name ON people (name_norm, contacts_only) WHERE status='active'")
    except BaseException:
        conn.execute("ROLLBACK TO people_scope")
        raise
    finally:
        conn.execute("RELEASE people_scope")


def _rebuild_thread_fts_if_needed(conn: sqlite3.Connection) -> None:
    messages = conn.execute("SELECT COUNT(*) AS n FROM thread_messages").fetchone()
    indexed = conn.execute("SELECT COUNT(*) AS n FROM thread_messages_fts").fetchone()
    if messages is None or indexed is None:
        return
    if int(messages["n"]) != int(indexed["n"]):
        conn.execute(
            "INSERT INTO thread_messages_fts(thread_messages_fts) VALUES('rebuild')"
        )
        logger.info(
            "conversation_fts_rebuild messages=%s indexed_before=%s",
            int(messages["n"]),
            int(indexed["n"]),
        )


def _note_from_row(row: sqlite3.Row) -> Note:
    return Note(
        id=int(row["id"]),
        body=str(row["body"]),
        body_norm=str(row["body_norm"]),
        source_message_id=_opt_int(row["source_message_id"]),
        source_chat_id=_opt_str(row["source_chat_id"]),
        status=str(row["status"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _person_from_row(row: sqlite3.Row) -> Person:
    return Person(
        id=int(row["id"]),
        name=str(row["name"]),
        name_norm=str(row["name_norm"]),
        relationship=_opt_str(row["relationship"]),
        how_you_know=_opt_str(row["how_you_know"]),
        preferences=_opt_str(row["preferences"]),
        phone=_opt_str(row["phone"]),
        address=_opt_str(row["address"]),
        source_message_id=_opt_int(row["source_message_id"]),
        source_chat_id=_opt_str(row["source_chat_id"]),
        status=str(row["status"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _opt_int(value: Any) -> int | None:
    return int(value) if value is not None else None


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _run_write(label: str, fn: Any) -> tuple[Any, str | None]:
    """Run a write once, then one automatic retry. Never logs row text."""
    last_code = "failed"
    for attempt in (0, 1):
        try:
            return fn(), None
        except sqlite3.Error:
            last_code = "failed"
            logger.warning(
                "%s sqlite_error attempt=%s",
                label,
                attempt,
            )
    return None, last_code


CALENDAR_MEMORY_PROVENANCE_FLAG = "HEARTH_NB_CALENDAR_MEMORY_PROVENANCE_ENABLED"


def save_note(
    store: NotebookBackend,
    *,
    body: str,
    source_message_id: int | None,
    source_chat_id: str | None,
    from_calendar: bool = False,
) -> tuple[Note | None, str]:
    """Insert a note, or return the existing active row with the same text.

    Codes: ``created``, ``already``, ``empty``, ``refused``, ``failed``.
    A retry does not insert a second row. A failed write leaves no new row.
    """
    from hearth_nb.undo_writes import record_note

    cleaned = normalize_body(body)
    if not cleaned:
        return None, "empty"
    if len(cleaned) > 2000:
        cleaned = cleaned[:2000]
    if contains_secret(cleaned):
        logger.info("note_action action=create status=refused")
        return None, "refused"

    def _write() -> tuple[Note, str]:
        if note_write_failure_armed():
            raise sqlite3.OperationalError("eval_note_write_blocked")
        with store._lock, store._conn:  # noqa: SLF001
            conn = store._conn  # noqa: SLF001
            existing = conn.execute(
                """
                SELECT * FROM notes
                WHERE status = 'active' AND body_norm = ?
                ORDER BY id LIMIT 1
                """,
                (cleaned,),
            ).fetchone()
            if existing is not None:
                return _note_from_row(existing), "already"
            now = _utc_now()
            cur = conn.execute(
                """
                INSERT INTO notes (
                    body, body_norm, source_message_id, source_chat_id,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'active', ?, ?)
                """,
                (_stored_note_body(body, cleaned), cleaned, source_message_id, source_chat_id, now, now),
            )
            if from_calendar and flag_env_value(CALENDAR_MEMORY_PROVENANCE_FLAG):
                # A side table keeps legacy Undo snapshots of the notes row valid.
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS calendar_note_sources (
                        note_id INTEGER PRIMARY KEY REFERENCES notes(id) ON DELETE CASCADE
                    )
                """)
                conn.execute("INSERT INTO calendar_note_sources VALUES (?)", (cur.lastrowid,))
            row = conn.execute(
                "SELECT * FROM notes WHERE id = ?",
                (int(cur.lastrowid),),
            ).fetchone()
            if row is not None:
                record_note(conn, "note_save", row, chat_id=source_chat_id)
        if row is None:
            raise sqlite3.OperationalError("note_insert_missing")
        return _note_from_row(row), "created"

    outcome, err = _run_write("note_create", _write)
    if err or outcome is None:
        logger.info("note_action action=create status=failed")
        return None, "failed"
    note, code = outcome
    logger.info("note_action action=create status=%s id=%s", code, note.id)
    return note, code


def list_active_notes(store: NotebookBackend) -> list[Note]:
    with store._lock:  # noqa: SLF001
        rows = store._conn.execute(  # noqa: SLF001
            """
            SELECT * FROM notes
            WHERE status = 'active'
            ORDER BY updated_at DESC, id DESC
            """
        ).fetchall()
    return [_note_from_row(row) for row in rows]


def search_notes(store: NotebookBackend, query: str, *, limit: int = 8) -> list[Note]:
    tokens = _tokens(query)
    if not tokens:
        return []
    with store._lock:  # noqa: SLF001
        conn = store._conn  # noqa: SLF001
        rows: list[sqlite3.Row] = []
        try:
            rows = conn.execute(
                """
                SELECT n.* FROM notes n
                JOIN notes_fts ON notes_fts.rowid = n.id
                WHERE notes_fts MATCH ? AND n.status = 'active'
                ORDER BY rank, n.updated_at DESC
                LIMIT ?
                """,
                (_fts_or(tokens), limit),
            ).fetchall()
        except sqlite3.OperationalError:
            logger.warning("note_search fts_error")
            rows = []
        if not rows:
            clause = " OR ".join("LOWER(body) LIKE ?" for _ in tokens)
            rows = conn.execute(
                f"""
                SELECT * FROM notes
                WHERE status = 'active' AND ({clause})
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                [f"%{token}%" for token in tokens] + [limit],
            ).fetchall()
    logger.info("note_action action=search status=ok hits=%s", len(rows))
    return [_note_from_row(row) for row in rows]


def update_note_body(
    store: NotebookBackend,
    note_id: int,
    body: str,
) -> tuple[Note | None, str]:
    from hearth_nb.undo_writes import note_write_chat, record_note

    chat_id = note_write_chat()
    cleaned = normalize_body(body)
    if not cleaned:
        return None, "empty"
    if contains_secret(cleaned):
        logger.info("note_action action=edit status=refused id=%s", note_id)
        return None, "refused"

    def _write() -> Note:
        if note_write_failure_armed():
            raise sqlite3.OperationalError("eval_note_write_blocked")
        now = _utc_now()
        with store._lock, store._conn:  # noqa: SLF001
            conn = store._conn  # noqa: SLF001
            if chat_id:
                conn.execute("BEGIN IMMEDIATE")
            prior = _note_snapshot(conn, note_id) if chat_id else None
            cur = conn.execute(
                """
                UPDATE notes
                SET body = ?, body_norm = ?, updated_at = ?, revision = revision + 1
                WHERE id = ? AND status = 'active'
                """,
                (_stored_note_body(body, cleaned), cleaned, now, note_id),
            )
            if cur.rowcount != 1:
                raise sqlite3.OperationalError("note_update_missing")
            row = conn.execute(
                "SELECT * FROM notes WHERE id = ?",
                (note_id,),
            ).fetchone()
            if prior is not None and row is not None:
                record_note(conn, "note_edit", row, before=prior, chat_id=chat_id)
        if row is None:
            raise sqlite3.OperationalError("note_update_missing")
        return _note_from_row(row)

    note, err = _run_write("note_edit", _write)
    if err or note is None:
        logger.info("note_action action=edit status=failed id=%s", note_id)
        return None, "failed"
    logger.info("note_action action=edit status=updated id=%s", note.id)
    return note, "updated"


def _note_snapshot(conn: sqlite3.Connection, note_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM notes WHERE id=?", (note_id,)).fetchone()


def _mark_note_deleted(conn: sqlite3.Connection, note_id: int, now: str, chat_id: str | None) -> bool:
    from hearth_nb.undo_writes import record_note

    prior = _note_snapshot(conn, note_id) if chat_id else None
    cur = conn.execute(
        """
        UPDATE notes SET status = 'deleted', updated_at = ?, revision = revision + 1
        WHERE id = ? AND status = 'active'
        """,
        (now, note_id),
    )
    if cur.rowcount == 1 and prior is not None:
        record_note(conn, "note_delete", _note_snapshot(conn, note_id), before=prior, chat_id=chat_id)
    return cur.rowcount == 1


def soft_delete_note(store: NotebookBackend, note_id: int) -> str:
    """Soft-delete one note. Safe to call again (``missing`` if already gone)."""

    from hearth_nb.undo_writes import note_write_chat

    chat_id = note_write_chat()

    def _write() -> str:
        with store._lock, store._conn as conn:  # noqa: SLF001
            if chat_id:
                conn.execute("BEGIN IMMEDIATE")
            return "deleted" if _mark_note_deleted(conn, note_id, _utc_now(), chat_id) else "missing"

    code, err = _run_write("note_delete", _write)
    if err or code is None:
        logger.info("note_action action=delete status=failed id=%s", note_id)
        return "failed"
    logger.info("note_action action=delete status=%s id=%s", code, note_id)
    return str(code)


def forget_calendar_notes(store: NotebookBackend) -> int | None:
    """Soft-delete active Calendar notes together. Return None on write failure."""
    from hearth_nb.undo_writes import note_write_chat

    if not flag_env_value(CALENDAR_MEMORY_PROVENANCE_FLAG):
        return 0
    chat_id = note_write_chat()

    def _write() -> int:
        with store._lock, store._conn as conn:  # noqa: SLF001
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'calendar_note_sources'"
            ).fetchone() is None:
                return 0
            rows = conn.execute("""
                SELECT notes.id FROM calendar_note_sources
                JOIN notes ON notes.id = calendar_note_sources.note_id
                WHERE notes.status = 'active'
            """).fetchall()
            now = _utc_now()
            return sum(_mark_note_deleted(conn, row[0], now, chat_id) for row in rows)

    count, _ = _run_write("calendar_notes_delete", _write)
    return count


def count_active_notes(store: NotebookBackend) -> int:
    with store._lock:  # noqa: SLF001
        row = store._conn.execute(  # noqa: SLF001
            "SELECT COUNT(*) AS n FROM notes WHERE status = 'active'"
        ).fetchone()
    return int(row["n"]) if row is not None else 0


def upsert_person(
    store: NotebookBackend,
    *,
    name: str,
    relationship: str | None = None,
    how_you_know: str | None = None,
    preferences: str | None = None,
    phone: str | None = None,
    address: str | None = None,
    source_message_id: int | None = None,
    source_chat_id: str | None = None,
    target_id: int | None = None,
) -> tuple[Person | None, str]:
    """Save by visible name, or update an exact record when given its ID."""
    cleaned = " ".join(name.strip().split())
    if not cleaned:
        return None, "empty"
    blob = " ".join(
        part
        for part in (cleaned, relationship, how_you_know, preferences, phone, address)
        if part
    )
    if contains_secret(blob):
        logger.info("people_action action=save status=refused")
        return None, "refused"
    name_norm = cleaned.casefold()

    def _write() -> tuple[Person | None, str]:
        now = _utc_now()
        with store._lock:  # noqa: SLF001
            conn = store._conn  # noqa: SLF001
            existing = conn.execute(
                """
                SELECT id FROM people
                WHERE status = 'active' AND name_norm = ? AND contacts_only <= ? AND id = COALESCE(?, id)
                ORDER BY contacts_only LIMIT 1
                """,
                (name_norm, contacts_memory_access.get(), target_id),
            ).fetchone()
            if existing is None:
                if target_id is not None:
                    return None, "failed"
                cur = conn.execute(
                    """
                    INSERT INTO people (
                        name, name_norm, relationship, how_you_know, preferences,
                        phone, address, source_message_id, source_chat_id,
                        status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                    """,
                    (
                        cleaned,
                        name_norm,
                        relationship,
                        how_you_know,
                        preferences,
                        phone,
                        address,
                        source_message_id,
                        source_chat_id,
                        now,
                        now,
                    ),
                )
                person_id = int(cur.lastrowid)
                code = "created"
            else:
                person_id = int(existing["id"])
                conn.execute(
                    """
                    UPDATE people SET
                        name = ?,
                        relationship = COALESCE(?, relationship),
                        how_you_know = COALESCE(?, how_you_know),
                        preferences = COALESCE(?, preferences),
                        phone = COALESCE(?, phone),
                        address = COALESCE(?, address),
                        source_message_id = COALESCE(?, source_message_id),
                        source_chat_id = COALESCE(?, source_chat_id),
                        contacts_only = MIN(contacts_only, ?),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        cleaned,
                        relationship,
                        how_you_know,
                        preferences,
                        phone,
                        address,
                        source_message_id,
                        source_chat_id,
                        int(target_id is not None),
                        now,
                        person_id,
                    ),
                )
                code = "updated"
            conn.commit()
            row = conn.execute(
                "SELECT * FROM people WHERE id = ?",
                (person_id,),
            ).fetchone()
        if row is None:
            raise sqlite3.OperationalError("person_upsert_missing")
        return _person_from_row(row), code

    outcome, err = _run_write("people_save", _write)
    if err or outcome is None:
        logger.info("people_action action=save status=failed")
        return None, "failed"
    person, code = outcome
    logger.info("people_action action=save status=%s", code)
    return person, code


def get_person_by_name(store: NotebookBackend, name: str) -> Person | None:
    name_norm = " ".join(name.strip().split()).casefold()
    if not name_norm:
        return None
    with store._lock:  # noqa: SLF001
        row = store._conn.execute(  # noqa: SLF001
            """
            SELECT * FROM people
            WHERE status = 'active' AND name_norm = ? AND contacts_only <= ?
            ORDER BY contacts_only LIMIT 1
            """,
            (name_norm, contacts_memory_access.get()),
        ).fetchone()
    return _person_from_row(row) if row is not None else None


def list_active_people(store: NotebookBackend) -> list[Person]:
    with store._lock:  # noqa: SLF001
        rows = store._conn.execute(  # noqa: SLF001
            "SELECT * FROM people WHERE status = 'active' AND contacts_only <= ? ORDER BY name_norm, id",
            (contacts_memory_access.get(),),
        ).fetchall()
    return [_person_from_row(row) for row in rows]


def get_people_by_relationship(store: NotebookBackend, relationship: str) -> list[Person]:
    rel = relationship.strip().casefold()
    if not rel:
        return []
    with store._lock:  # noqa: SLF001
        rows = store._conn.execute(  # noqa: SLF001
            """
            SELECT * FROM people
            WHERE status = 'active' AND LOWER(relationship) = ? AND contacts_only <= ?
            ORDER BY name ASC
            """,
            (rel, contacts_memory_access.get()),
        ).fetchall()
    return [_person_from_row(row) for row in rows]


def count_people_named(store: NotebookBackend, name: str) -> int:
    name_norm = " ".join(name.strip().split()).casefold()
    with store._lock:  # noqa: SLF001
        row = store._conn.execute(  # noqa: SLF001
            """
            SELECT COUNT(*) AS n FROM people
            WHERE status = 'active' AND name_norm = ? AND contacts_only <= ?
            """,
            (name_norm, contacts_memory_access.get()),
        ).fetchone()
    return int(row["n"]) if row is not None else 0


def rename_person(store: NotebookBackend, person_id: int, new_name: str) -> tuple[Person | None, str]:
    cleaned = " ".join(new_name.strip().split())
    if not cleaned or contains_secret(cleaned):
        return None, "refused"
    name_norm = cleaned.casefold()

    def _write() -> Person:
        now = _utc_now()
        with store._lock:  # noqa: SLF001
            conn = store._conn  # noqa: SLF001
            cur = conn.execute(
                """
                UPDATE people
                SET name = ?, name_norm = ?, updated_at = ?
                WHERE id = ? AND status = 'active' AND contacts_only <= ?
                """,
                (cleaned, name_norm, now, person_id, contacts_memory_access.get()),
            )
            conn.commit()
            if cur.rowcount != 1:
                raise sqlite3.OperationalError("person_rename_missing")
            row = conn.execute(
                "SELECT * FROM people WHERE id = ?",
                (person_id,),
            ).fetchone()
        if row is None:
            raise sqlite3.OperationalError("person_rename_missing")
        return _person_from_row(row)

    person, err = _run_write("people_rename", _write)
    if err or person is None:
        logger.info("people_action action=correct status=failed")
        return None, "failed"
    logger.info("people_action action=correct status=updated")
    return person, "updated"


def soft_delete_person(store: NotebookBackend, person_id: int) -> str:
    def _write() -> str:
        now = _utc_now()
        with store._lock:  # noqa: SLF001
            cur = store._conn.execute(  # noqa: SLF001
                """
                UPDATE people SET status = 'deleted', updated_at = ?
                WHERE id = ? AND status = 'active' AND contacts_only <= ?
                """,
                (now, person_id, contacts_memory_access.get()),
            )
            store._conn.commit()  # noqa: SLF001
        return "deleted" if cur.rowcount == 1 else "missing"

    code, err = _run_write("people_forget", _write)
    if err or code is None:
        logger.info("people_action action=forget status=failed")
        return "failed"
    logger.info("people_action action=forget status=%s", code)
    return str(code)


def save_pending_contact(
    store: NotebookBackend,
    *,
    chat_id: str,
    kind: str,
    person_name: str,
    value: str,
    source_message_id: int | None,
) -> None:
    if kind not in {"phone", "address"} or contains_secret(value):
        logger.info("people_action action=confirm status=refused kind=%s", kind)
        return
    with store._lock:  # noqa: SLF001
        store._conn.execute(  # noqa: SLF001
            """
            INSERT INTO pending_notebook_confirmations (
                chat_id, kind, person_name, value, source_message_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                kind = excluded.kind,
                person_name = excluded.person_name,
                value = excluded.value,
                source_message_id = excluded.source_message_id,
                created_at = excluded.created_at
            """,
            (str(chat_id), kind, person_name.strip(), value.strip(), source_message_id, _utc_now()),
        )
        store._conn.commit()  # noqa: SLF001
    logger.info("people_action action=confirm status=asked kind=%s", kind)


def get_pending_contact(store: NotebookBackend, chat_id: str) -> PendingContact | None:
    with store._lock:  # noqa: SLF001
        row = store._conn.execute(  # noqa: SLF001
            """
            SELECT chat_id, kind, person_name, value, source_message_id
            FROM pending_notebook_confirmations WHERE chat_id = ?
            """,
            (str(chat_id),),
        ).fetchone()
    if row is None:
        return None
    return PendingContact(
        chat_id=str(row["chat_id"]),
        kind=str(row["kind"]),
        person_name=str(row["person_name"]),
        value=str(row["value"]),
        source_message_id=_opt_int(row["source_message_id"]),
    )


def clear_pending_contact(store: NotebookBackend, chat_id: str) -> None:
    with store._lock:  # noqa: SLF001
        store._conn.execute(  # noqa: SLF001
            "DELETE FROM pending_notebook_confirmations WHERE chat_id = ?",
            (str(chat_id),),
        )
        store._conn.commit()  # noqa: SLF001


def search_conversations(
    store: NotebookBackend,
    *,
    chat_id: str,
    query: str,
    exclude_message_id: int | None = None,
    limit: int = 5,
) -> tuple[list[ConversationHit], str]:
    """Search this chat only. No writes. Codes: ``ok``, ``empty_query``, ``failed``."""
    tokens = _tokens(query)
    if not tokens:
        logger.info(
            "conversation_search chat_id_present=%s hits=0 status=empty_query",
            bool(chat_id),
        )
        return [], "empty_query"
    try:
        hits = _search_message_hits(
            store,
            chat_id=str(chat_id),
            tokens=tokens,
            exclude_message_id=exclude_message_id,
            limit=limit,
        )
    except sqlite3.Error:
        logger.warning("conversation_search status=failed")
        return [], "failed"
    if hits:
        ranked = sorted(hits, key=lambda hit: _hit_rank(hit, tokens), reverse=True)
        logger.info("conversation_search hits=%s status=ok kind=message", len(ranked))
        return ranked[:1], "ok"
    summaries = _search_summary_hits(store, chat_id=str(chat_id), tokens=tokens)
    logger.info(
        "conversation_search hits=%s status=ok kind=%s",
        len(summaries),
        "summary" if summaries else "none",
    )
    return summaries[:1], "ok"


def _hit_rank(hit: ConversationHit, tokens: list[str]) -> tuple[int, int, int]:
    lowered = hit.content.lower()
    overlap = sum(1 for token in tokens if token in lowered)
    user_bonus = 1 if hit.role == "user" else 0
    return (overlap, user_bonus, hit.id)


def _search_message_hits(
    store: NotebookBackend,
    *,
    chat_id: str,
    tokens: list[str],
    exclude_message_id: int | None,
    limit: int,
) -> list[ConversationHit]:
    with store._lock:  # noqa: SLF001
        conn = store._conn  # noqa: SLF001
        rows: list[sqlite3.Row] = []
        try:
            rows = conn.execute(
                """
                SELECT m.id, m.chat_id, m.role, m.content, m.created_at
                FROM thread_messages m
                JOIN thread_messages_fts ON thread_messages_fts.rowid = m.id
                WHERE thread_messages_fts MATCH ?
                  AND m.chat_id = ?
                ORDER BY rank, m.id DESC
                LIMIT ?
                """,
                (_fts_or(tokens), chat_id, max(limit * 3, limit)),
            ).fetchall()
        except sqlite3.OperationalError:
            logger.warning("conversation_search fts_error")
            rows = []
        if not rows:
            clause = " OR ".join("LOWER(content) LIKE ?" for _ in tokens)
            rows = conn.execute(
                f"""
                SELECT id, chat_id, role, content, created_at
                FROM thread_messages
                WHERE chat_id = ? AND ({clause})
                ORDER BY id DESC
                LIMIT ?
                """,
                [chat_id, *[f"%{token}%" for token in tokens], limit],
            ).fetchall()
    hits: list[ConversationHit] = []
    for row in rows:
        message_id = int(row["id"])
        if exclude_message_id is not None and message_id == exclude_message_id:
            continue
        if str(row["chat_id"]) != chat_id:
            continue
        hits.append(
            ConversationHit(
                id=message_id,
                chat_id=str(row["chat_id"]),
                role=str(row["role"]),
                content=str(row["content"]),
                created_at=str(row["created_at"]),
            )
        )
    return hits


def _search_summary_hits(
    store: NotebookBackend,
    *,
    chat_id: str,
    tokens: list[str],
) -> list[ConversationHit]:
    """Optional HEA-70 summaries. Verbatim message hits win when they exist."""
    with store._lock:  # noqa: SLF001
        conn = store._conn  # noqa: SLF001
        exists = conn.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'thread_summaries'
            """
        ).fetchone()
        if exists is None:
            return []
        columns = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(thread_summaries)").fetchall()
        }
        if "chat_id" not in columns:
            return []
        text_col = "summary" if "summary" in columns else ("body" if "body" in columns else None)
        if text_col is None:
            return []
        when_col = "created_at" if "created_at" in columns else (
            "updated_at" if "updated_at" in columns else None
        )
        when_sql = when_col if when_col else "''"
        clause = " AND ".join(f"LOWER({text_col}) LIKE ?" for _ in tokens)
        rows = conn.execute(
            f"""
            SELECT {text_col} AS body, {when_sql} AS created_at
            FROM thread_summaries
            WHERE chat_id = ? AND {clause}
            LIMIT 3
            """,
            [chat_id, *[f"%{token}%" for token in tokens]],
        ).fetchall()
    return [
        ConversationHit(
            id=0,
            chat_id=chat_id,
            role="summary",
            content=str(row["body"]),
            created_at=str(row["created_at"] or ""),
            kind="summary",
        )
        for row in rows
    ]


def count_messages(store: NotebookBackend, chat_id: str | None = None) -> int:
    with store._lock:  # noqa: SLF001
        if chat_id is None:
            row = store._conn.execute(  # noqa: SLF001
                "SELECT COUNT(*) AS n FROM thread_messages"
            ).fetchone()
        else:
            row = store._conn.execute(  # noqa: SLF001
                "SELECT COUNT(*) AS n FROM thread_messages WHERE chat_id = ?",
                (str(chat_id),),
            ).fetchone()
    return int(row["n"]) if row is not None else 0


def iter_messages(store: NotebookBackend) -> list[ConversationHit]:
    with store._lock:  # noqa: SLF001
        rows = store._conn.execute(  # noqa: SLF001
            """
            SELECT id, chat_id, role, content, created_at
            FROM thread_messages
            ORDER BY id ASC
            """
        ).fetchall()
    return [
        ConversationHit(
            id=int(row["id"]),
            chat_id=str(row["chat_id"]),
            role=str(row["role"]),
            content=str(row["content"]),
            created_at=str(row["created_at"]),
        )
        for row in rows
    ]


def clear_notebook_for_eval(store: NotebookBackend) -> None:
    """Drop notes, people, and contact confirmations. Threads stay put."""
    set_note_write_failure_for_eval(False)
    with store._lock:  # noqa: SLF001
        conn = store._conn  # noqa: SLF001
        conn.execute("DELETE FROM notes")
        conn.execute("DELETE FROM people")
        conn.execute("DELETE FROM pending_notebook_confirmations")
        conn.commit()
