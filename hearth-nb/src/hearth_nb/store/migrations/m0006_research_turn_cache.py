"""Lazy schema for multi-step research reply cache (HEA-98).

Not registered in ``migrate._MIGRATIONS_BY_VERSION``: with the research flag off,
opening ``hearth.db`` must not bump schema version or create this table. The table
is ensured on first cache use when ``HEARTH_NB_RESEARCH_ENABLED`` is on.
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