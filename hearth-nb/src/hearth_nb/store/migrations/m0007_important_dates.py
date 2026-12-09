"""Annual dates and their next scheduled reminder."""

import sqlite3


def upgrade(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS important_dates (
            chat_id TEXT NOT NULL,
            name_key TEXT NOT NULL,
            name TEXT NOT NULL,
            kind TEXT NOT NULL,
            day TEXT NOT NULL,
            lead INTEGER,
            tz TEXT NOT NULL,
            due_ms INTEGER,
            PRIMARY KEY (chat_id, name_key, kind)
        )
    """)
