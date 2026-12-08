"""Notes, people, and FTS tables (shared schema with eval notebook rules)."""

from __future__ import annotations

import sqlite3

from hearth_nb.notebook.store import init_notebook_schema


def upgrade(conn: sqlite3.Connection) -> None:
    init_notebook_schema(conn)