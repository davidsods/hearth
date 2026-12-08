"""Thread-history sessions live in ``hearth.db``, not a separate ``sessions.sqlite3``."""

from __future__ import annotations

import threading
from pathlib import Path

from nanobot.session.sqlite_store import SqliteSessionStore


class HearthThreadSessionStore(SqliteSessionStore):
    """Nanobot session tables in the unified hearth database file."""

    def __init__(self, db_path: Path) -> None:
        self.path = db_path.expanduser().resolve()
        self._local = threading.local()