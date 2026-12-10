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
    from hearth_nb.settings import get_settings

    override = get_settings().hearth_db.strip()
    if override:
        return Path(override).expanduser()
    return Path(data_dir).expanduser() / "nb" / "hearth.db"


def resolve_backups_dir(data_dir: Path) -> Path:
    """``$HEARTH_DATA_DIR/backups`` (e.g. ``~/Library/Application Support/Hearth/backups``)."""
    return Path(data_dir).expanduser().resolve() / "backups"


def _chmod_secure_db_files(db_path: Path) -> None:
    mode = stat.S_IRUSR | stat.S_IWUSR
    path = db_path.expanduser()
    for candidate in (
        path,
        path.with_name(path.name + "-wal"),
        path.with_name(path.name + "-shm"),
    ):
        with suppress(OSError):
            if candidate.is_file():
                os.chmod(candidate, mode)


def _connect_and_migrate(path: Path) -> sqlite3.Connection:
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        with suppress(sqlite3.DatabaseError):
            conn.execute("PRAGMA journal_mode = WAL")
        _chmod_secure_db_files(path)
        apply_migrations(conn)
        conn.commit()
    except BaseException:
        conn.close()
        raise
    _chmod_secure_db_files(path)
    return conn


def open_hearth_connection(db_path: Path) -> sqlite3.Connection:
    """Open ``hearth.db``, apply migrations, set WAL + permissions; reuse shared handle."""
    resolved = db_path.expanduser().resolve()
    key = str(resolved)
    with _HANDLE_LOCK:
        existing = _HANDLES.get(key)
        if existing is not None:
            return existing.conn
    conn = _connect_and_migrate(resolved)
    with _HANDLE_LOCK:
        existing = _HANDLES.get(key)
        if existing is not None:
            conn.close()
            return existing.conn
        handle = HearthDbHandle(path=resolved, conn=conn, lock=threading.RLock())
        _HANDLES[key] = handle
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
    open_hearth_connection(db_path)
    key = str(db_path)
    with _HANDLE_LOCK:
        handle = _HANDLES[key]
        return handle


def drop_hearth_db_handle(db_path: Path) -> None:
    """Close and forget a cached ``hearth.db`` handle (e.g. after restore)."""
    key = str(db_path.expanduser().resolve())
    with _HANDLE_LOCK:
        handle = _HANDLES.pop(key, None)
    if handle is not None:
        handle.close()


def reset_hearth_db_connection_cache() -> None:
    """Close all cached ``hearth.db`` handles (e.g. restore failure rollback)."""
    with _HANDLE_LOCK:
        for handle in _HANDLES.values():
            handle.close()
        _HANDLES.clear()


def reset_hearth_db_cache_for_tests() -> None:
    reset_hearth_db_connection_cache()
    from hearth_nb.document_memory import reset_document_memory_stores_for_tests

    reset_document_memory_stores_for_tests()


__all__ = [
    "HearthDbHandle",
    "SchemaTooNewError",
    "apply_migrations",
    "drop_hearth_db_handle",
    "get_hearth_db",
    "open_hearth_connection",
    "reset_hearth_db_connection_cache",
    "reset_hearth_db_cache_for_tests",
    "resolve_backups_dir",
    "resolve_hearth_db_path",
]