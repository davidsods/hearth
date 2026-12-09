"""File organize executions keyed by approval id (HEA-91)."""

import sqlite3


def upgrade(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS file_organize_by_approval (
            approval_id TEXT PRIMARY KEY,
            plan_hash TEXT NOT NULL,
            outcome_message TEXT NOT NULL,
            inverse_json TEXT NOT NULL,
            written_at TEXT NOT NULL
        )
        """
    )
