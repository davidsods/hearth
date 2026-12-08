"""Per-chat latest Telegram photo OCR block (HEA-87 follow-up)."""

from __future__ import annotations

import sqlite3

from hearth_nb.store.sql_batch import execute_sql_statements

_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS thread_photos (
        chat_id TEXT PRIMARY KEY,
        telegram_message_id TEXT NOT NULL,
        image_block TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
)


def upgrade(conn: sqlite3.Connection) -> None:
    execute_sql_statements(conn, _STATEMENTS)