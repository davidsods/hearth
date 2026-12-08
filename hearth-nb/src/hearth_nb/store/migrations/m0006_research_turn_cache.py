"""Cache completed multi-step research replies per inbound message (HEA-98).

Schema is applied only when ``HEARTH_NB_RESEARCH_ENABLED`` is on at migration
time, or lazily on first cache use when the flag is enabled later.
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
    from hearth_nb.research_turn import nb_research_enabled

    if not nb_research_enabled():
        return
    ensure_research_turn_cache_table(conn)