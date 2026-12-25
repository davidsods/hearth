"""Persist routine pauses, alternate-week anchors and changes to future runs."""

import sqlite3


def upgrade(conn: sqlite3.Connection) -> None:
    for column in ("paused_until_ms INTEGER", "anchor_ms INTEGER", "updated_ms INTEGER NOT NULL DEFAULT 0",
                   "read_only INTEGER NOT NULL DEFAULT 0"):
        if not conn.execute("SELECT 1 FROM pragma_table_info('scheduled_jobs') WHERE name=?", (column.split()[0],)).fetchone():
            conn.execute(f"ALTER TABLE scheduled_jobs ADD COLUMN {column}")
