"""Nanobot session tables for HEA-194 multi-turn context in ``hearth.db``.

Version 3 is reserved for HEA-239 pending-approvals reshaping (PR #267).
"""

from __future__ import annotations

import sqlite3


def upgrade(conn: sqlite3.Connection) -> None:
    from nanobot.session.sqlite_store import _SCHEMA_MIGRATIONS

    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    target = len(_SCHEMA_MIGRATIONS)
    for migrate in _SCHEMA_MIGRATIONS[version:]:
        migrate(conn)
    if version != target:
        conn.execute(f"PRAGMA user_version = {target}")
    conn.execute(
        """
        INSERT OR IGNORE INTO storage_meta (key, value)
        VALUES ('jsonl_import', 'complete')
        """
    )