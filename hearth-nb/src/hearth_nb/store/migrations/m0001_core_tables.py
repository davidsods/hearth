"""Hearth-owned tables (not nanobot session tables)."""

from __future__ import annotations

import sqlite3

from hearth_nb.store.sql_batch import execute_sql_statements

# One statement per entry (triggers/indexes split) for transactional migrations.
_STATEMENTS: tuple[str, ...] = (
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
    """,
    """
    CREATE TABLE IF NOT EXISTS preferences (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'user',
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS action_journal (
        id TEXT PRIMARY KEY,
        chat_id TEXT NOT NULL,
        action_type TEXT NOT NULL,
        forward_json TEXT NOT NULL,
        inverse_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        undone_at TEXT,
        source_message_id TEXT,
        undoable INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_action_journal_source
        ON action_journal(source_message_id)
        WHERE source_message_id IS NOT NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS undo_turn_log (
        source_message_id TEXT PRIMARY KEY,
        chat_id TEXT NOT NULL,
        reply_text TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    # Provisional layout for the current approval gate; HEA-239 will reshape this
    # table in a later numbered migration (m0003+). Do not extend the schema here.
    """
    CREATE TABLE IF NOT EXISTS pending_approvals (
        chat_id TEXT PRIMARY KEY,
        action_type TEXT,
        payload_json TEXT,
        created_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS reminders (
        id TEXT PRIMARY KEY,
        source_message_id TEXT UNIQUE,
        chat_id TEXT,
        text TEXT,
        due_at_utc TEXT,
        tz TEXT,
        status TEXT,
        created_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS list_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id TEXT NOT NULL,
        list_key TEXT NOT NULL,
        list_label TEXT NOT NULL,
        item_text TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_list_items_chat_key
        ON list_items (chat_id, list_key)
    """,
    """
    CREATE TABLE IF NOT EXISTS briefing_schedule (
        chat_id TEXT PRIMARY KEY,
        hour INTEGER,
        minute INTEGER,
        tz TEXT,
        enabled INTEGER,
        last_fired_local_date TEXT,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS skills (
        id TEXT PRIMARY KEY,
        name TEXT,
        description TEXT,
        status TEXT,
        instructions_md TEXT,
        manifest_json TEXT,
        proposed_by TEXT,
        created_at TEXT,
        enabled_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS skill_allowlist (
        id TEXT PRIMARY KEY,
        content_hash TEXT
    )
    """,
)


def upgrade(conn: sqlite3.Connection) -> None:
    execute_sql_statements(conn, _STATEMENTS)