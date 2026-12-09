"""Cache table for multi-step research replies (HEA-98).

``upgrade`` always runs ``CREATE TABLE IF NOT EXISTS``: the table is empty and unused
until ``HEARTH_NB_RESEARCH_ENABLED`` is on, so flag-off behavior stays a no-op while
schema version 6 stays ordered after m0005 and tracked in ``hearth_schema_version``.
"""

from __future__ import annotations

import sqlite3

from hearth_nb.store.sql_batch import execute_sql_statements

_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS research_turn_cache (
        chat_id TEXT NOT NULL,
        source_message_id TEXT NOT NULL,
        reply_text TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (chat_id, source_message_id)
    )
    """,
)


def ensure_research_turn_cache_table(conn: sqlite3.Connection) -> None:
    execute_sql_statements(conn, _STATEMENTS)


def upgrade(conn: sqlite3.Connection) -> None:
    ensure_research_turn_cache_table(conn)