"""Nanobot session tables for HEA-194 multi-turn context in ``hearth.db``.

SQL mirrors nanobot-ai 0.4.2 ``SqliteSessionStore`` schema migrations (MIT) so
``hearth.db`` can be opened without importing nanobot in the daemon-only CI venv.
Version 3 is reserved for HEA-239 pending-approvals reshaping (PR #267).
"""

from __future__ import annotations

import sqlite3

from hearth_nb.store.sql_batch import execute_sql_statements

_NANOBOT_SESSION_USER_VERSION = 6

_SESSION_SCHEMA_V1: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS storage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS sessions (
        key TEXT PRIMARY KEY, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        metadata TEXT NOT NULL, provider_state TEXT, last_archived INTEGER NOT NULL,
        revision INTEGER NOT NULL, generation TEXT NOT NULL,
        title TEXT NOT NULL, preview TEXT NOT NULL, visible_updated_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS messages (
        session_key TEXT NOT NULL REFERENCES sessions(key) ON DELETE CASCADE,
        position INTEGER NOT NULL, record TEXT NOT NULL,
        PRIMARY KEY (session_key, position)
    )""",
    """CREATE TABLE IF NOT EXISTS checkpoints (
        session_key TEXT PRIMARY KEY REFERENCES sessions(key) ON DELETE CASCADE,
        record TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS pending_inputs (
        session_key TEXT NOT NULL REFERENCES sessions(key) ON DELETE CASCADE,
        kind TEXT NOT NULL, position INTEGER NOT NULL, record TEXT NOT NULL,
        PRIMARY KEY (session_key, kind, position)
    )""",
    "CREATE INDEX IF NOT EXISTS sessions_updated ON sessions(updated_at DESC)",
)

_SESSION_SCHEMA_V2: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS history_heads (
        session_key TEXT PRIMARY KEY REFERENCES sessions(key) ON DELETE CASCADE,
        revision INTEGER NOT NULL DEFAULT 0,
        updated_at_ms INTEGER NOT NULL DEFAULT 0,
        preview TEXT NOT NULL DEFAULT '', user_preview TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS history_turns (
        session_key TEXT NOT NULL REFERENCES sessions(key) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL, record_count INTEGER NOT NULL,
        byte_count INTEGER NOT NULL, user_count INTEGER NOT NULL,
        completed INTEGER NOT NULL,
        PRIMARY KEY (session_key, ordinal)
    )""",
    """CREATE TABLE IF NOT EXISTS history_entries (
        session_key TEXT NOT NULL, turn_ordinal INTEGER NOT NULL,
        position INTEGER NOT NULL, kind TEXT NOT NULL, record TEXT NOT NULL,
        PRIMARY KEY (session_key, turn_ordinal, position),
        FOREIGN KEY (session_key, turn_ordinal)
            REFERENCES history_turns(session_key, ordinal) ON DELETE CASCADE
    )""",
)


def _apply_session_schema_steps(conn: sqlite3.Connection) -> None:
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version < 1:
        execute_sql_statements(conn, _SESSION_SCHEMA_V1)
        version = 1
    if version < 2:
        execute_sql_statements(conn, _SESSION_SCHEMA_V2)
        version = 2
    if version < 3:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS session_archives (
                key TEXT PRIMARY KEY, archived_at TEXT NOT NULL
            )"""
        )
        version = 3
    if version < 4:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS session_archives_v4 (
                key TEXT PRIMARY KEY REFERENCES sessions(key)
                    ON DELETE NO ACTION DEFERRABLE INITIALLY DEFERRED,
                archived_at TEXT NOT NULL
            )"""
        )
        conn.execute(
            """INSERT OR IGNORE INTO session_archives_v4 (key, archived_at)
            SELECT archives.key, archives.archived_at FROM session_archives AS archives
            JOIN sessions ON sessions.key = archives.key"""
        )
        conn.execute("DROP TABLE IF EXISTS session_archives")
        conn.execute("ALTER TABLE session_archives_v4 RENAME TO session_archives")
        version = 4
    if version < 5:
        conn.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS history_input_identity ON history_entries (
                session_key, json_extract(record, '$.content.input_id')
            ) WHERE kind='input'"""
        )
        version = 5
    if version < 6:
        conn.execute(
            """CREATE INDEX IF NOT EXISTS sessions_subagent_origin_turn_id ON sessions (
                json_extract(metadata, '$.parent_session_key'),
                json_extract(metadata, '$.subagent_task.origin_turn_id')
            ) WHERE json_extract(metadata, '$.session_type')='subagent'
                AND json_type(metadata, '$.parent_session_key')='text'
                AND json_type(metadata, '$.subagent_task.origin_turn_id')='text'"""
        )
    conn.execute(f"PRAGMA user_version = {_NANOBOT_SESSION_USER_VERSION}")


def upgrade(conn: sqlite3.Connection) -> None:
    _apply_session_schema_steps(conn)
    conn.execute(
        """
        INSERT OR IGNORE INTO storage_meta (key, value)
        VALUES ('jsonl_import', 'complete')
        """
    )