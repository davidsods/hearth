"""Run DDL one statement at a time so migrations stay inside a single transaction."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable


def execute_sql_statements(conn: sqlite3.Connection, statements: Iterable[str]) -> None:
    for stmt in statements:
        text = stmt.strip()
        if text:
            conn.execute(text)