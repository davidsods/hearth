"""Scheduled jobs: a saved request run on a schedule (HEA-336)."""

import sqlite3


def upgrade(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS scheduled_jobs (
            id TEXT PRIMARY KEY,
            chat_id TEXT NOT NULL,
            cron_expr TEXT NOT NULL,
            tz TEXT NOT NULL,
            schedule_text TEXT NOT NULL,
            request_text TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL,
            last_fired_slot_ms INTEGER
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_scheduled_jobs_chat ON scheduled_jobs (chat_id)"
    )
