"""Cache completed multi-step research replies per inbound message (HEA-98)."""

from __future__ import annotations

import sqlite3

from hearth_nb.store.sql_batch import execute_sql_statements

_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS research_turn_cache (
        source_message_id TEXT PRIMARY KEY,
        chat_id TEXT NOT NULL,
        reply_text TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
)


def upgrade(conn: sqlite3.Connection) -> None:
    execute_sql_statements(conn, _STATEMENTS)