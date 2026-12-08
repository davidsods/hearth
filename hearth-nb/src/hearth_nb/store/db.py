"""Single ``hearth.db`` connection helper (WAL, busy timeout, migrations at open)."""

from __future__ import annotations

import os
import sqlite3
import stat
import threading
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from hearth_nb.store.migrate import SchemaTooNewError, apply_migrations

_HANDLES: dict[str, HearthDbHandle] = {}
_HANDLE_LOCK = threading.Lock()


def resolve_hearth_db_path(data_dir: Path) -> Path:
    """``$HEARTH_DATA_DIR/nb/hearth.db``; override via ``HEARTH_HEARTH_DB``."""
    override = os.environ.get("HEARTH_HEARTH_DB", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(data_dir).expanduser() / "nb" / "hearth.db"


def open_hearth_connection(db_path: Path) -> sqlite3.Connection:
    """Open ``hearth.db``, apply migrations, set WAL + permissions."""
    path = db_path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        with suppress(sqlite3.DatabaseError):
            conn.execute("PRAGMA journal_mode = WAL")
        apply_migrations(conn)
        conn.commit()
    except BaseException:
        conn.close()
        raise
    with suppress(OSError):
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    return conn


@dataclass
class HearthDbHandle:
    path: Path
    conn: sqlite3.Connection
    lock: threading.RLock

    def close(self) -> None:
        with self.lock:
            with suppress(Exception):
                self.conn.close()


def lookup_hearth_handle(db_path: Path) -> HearthDbHandle | None:
    path = db_path.expanduser().resolve()
    with _HANDLE_LOCK:
        for handle in _HANDLES.values():
            if handle.path.resolve() == path:
                return handle
    return None


def get_hearth_db(data_dir: Path) -> HearthDbHandle:
    """Process-wide handle for one ``hearth.db`` path (migrations run once)."""
    db_path = resolve_hearth_db_path(data_dir).expanduser().resolve()
    key = str(db_path)
    with _HANDLE_LOCK:
        handle = _HANDLES.get(key)
        if handle is None:
            conn = open_hearth_connection(db_path)
            handle = HearthDbHandle(path=db_path, conn=conn, lock=threading.RLock())
            _HANDLES[key] = handle
        return handle


def reset_hearth_db_cache_for_tests() -> None:
    with _HANDLE_LOCK:
        for handle in _HANDLES.values():
            handle.close()
        _HANDLES.clear()


__all__ = [
    "HearthDbHandle",
    "SchemaTooNewError",
    "apply_migrations",
    "get_hearth_db",
    "open_hearth_connection",
    "reset_hearth_db_cache_for_tests",
    "resolve_hearth_db_path",
]