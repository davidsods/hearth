"""Recurring reminders (HEA-433): one side row per series, so ``reminders`` keeps its shape."""

import sqlite3


def upgrade(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS reminder_recurrence (
            reminder_id TEXT PRIMARY KEY,
            rule TEXT NOT NULL,
            cron_expr TEXT NOT NULL,
            tz TEXT NOT NULL,
            description TEXT NOT NULL,
            last_fired_at TEXT,
            skip_next INTEGER NOT NULL DEFAULT 0
        )
        """
    )
