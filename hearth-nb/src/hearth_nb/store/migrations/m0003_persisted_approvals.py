"""HEA-239: persisted approval rows (separate from legacy ``pending_approvals``)."""

from __future__ import annotations

import sqlite3

from hearth_nb.store.sql_batch import execute_sql_statements

_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS approvals (
        id TEXT PRIMARY KEY,
        tool TEXT NOT NULL,
        args_json TEXT NOT NULL,
        description TEXT NOT NULL,
        impact TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        status TEXT NOT NULL,
        outcome_message TEXT,
        extra_json TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_approvals_chat_user_status
        ON approvals(chat_id, user_id, status)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_approvals_chat_status
        ON approvals(chat_id, status)
    """,
)


def upgrade(conn: sqlite3.Connection) -> None:
    execute_sql_statements(conn, _STATEMENTS)