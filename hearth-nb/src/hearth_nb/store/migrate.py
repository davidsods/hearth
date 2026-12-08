"""Forward-only numbered migrations tracked in ``hearth_schema_version``."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Callable

from hearth_nb.store.migrations.m0001_core_tables import upgrade as _migrate_1
from hearth_nb.store.migrations.m0002_notebook import upgrade as _migrate_2
from hearth_nb.store.migrations.m0003_persisted_approvals import upgrade as _migrate_3

MigrationFn = Callable[[sqlite3.Connection], None]

# Append-only: never reorder or remove entries.
_MIGRATIONS: tuple[MigrationFn, ...] = (
    _migrate_1,
    _migrate_2,
    _migrate_3,
)

CURRENT_SCHEMA_VERSION: int = len(_MIGRATIONS)


class SchemaTooNewError(RuntimeError):
    """Live database was migrated by a newer engine than this build understands."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _installed_version(conn: sqlite3.Connection) -> int:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS hearth_schema_version (
            version INTEGER NOT NULL PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )
    row = conn.execute("SELECT MAX(version) FROM hearth_schema_version").fetchone()
    return int(row[0] or 0)


def apply_migrations(conn: sqlite3.Connection) -> None:
    """Apply pending migrations atomically; safe to call on every open."""
    while True:
        installed = _installed_version(conn)
        if installed > CURRENT_SCHEMA_VERSION:
            raise SchemaTooNewError(
                f"hearth.db schema version {installed} is newer than this engine "
                f"(supports up to {CURRENT_SCHEMA_VERSION}); upgrade hearth-nb before starting"
            )
        if installed >= CURRENT_SCHEMA_VERSION:
            return

        target = installed + 1
        conn.execute("BEGIN IMMEDIATE")
        try:
            if conn.execute(
                "SELECT 1 FROM hearth_schema_version WHERE version = ?",
                (target,),
            ).fetchone():
                conn.commit()
                continue

            _MIGRATIONS[target - 1](conn)
            conn.execute(
                "INSERT INTO hearth_schema_version (version, applied_at) VALUES (?, ?)",
                (target, _utc_now()),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            # Another process applied this version between our read and INSERT.
            conn.rollback()
            continue
        except BaseException:
            conn.rollback()
            raise