"""Forward-only numbered migrations tracked in ``hearth_schema_version``.

Migration numbers may skip in older builds; the runner applies every
registered version that is not yet recorded, in ascending order.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Callable

from hearth_nb.notebook.store import init_people_scope
from hearth_nb.store.migrations.m0001_core_tables import upgrade as _migrate_1
from hearth_nb.store.migrations.m0002_notebook import upgrade as _migrate_2
from hearth_nb.store.migrations.m0003_persisted_approvals import upgrade as _migrate_3
from hearth_nb.store.migrations.m0004_chat_history import upgrade as _migrate_4
from hearth_nb.store.migrations.m0005_thread_photos import upgrade as _migrate_5
from hearth_nb.store.migrations.m0006_research_turn_cache import upgrade as _migrate_6
from hearth_nb.store.migrations.m0007_important_dates import upgrade as _migrate_7
from hearth_nb.store.migrations.m0008_file_organize import upgrade as _migrate_8
from hearth_nb.store.migrations.m0009_scheduled_jobs import upgrade as _migrate_9
from hearth_nb.store.migrations.m0010_reminder_recurrence import upgrade as _migrate_10
from hearth_nb.store.migrations.m0011_list_deadlines import upgrade as _migrate_11
from hearth_nb.store.migrations.m0012_routines import upgrade as _migrate_12

MigrationFn = Callable[[sqlite3.Connection], None]

# Append-only: never remove a version key. Gaps are intentional (e.g. ship m0004 before m0003).
# m0006 (HEA-98) uses CREATE TABLE IF NOT EXISTS only; research stays off until the flag is on.
_MIGRATIONS_BY_VERSION: dict[int, MigrationFn] = {
    1: _migrate_1,
    2: _migrate_2,
    3: _migrate_3,
    4: _migrate_4,
    5: _migrate_5,
    6: _migrate_6,
    7: _migrate_7,
    8: _migrate_8,
    9: _migrate_9,
    10: _migrate_10,
    11: _migrate_11,
    12: _migrate_12,
    13: init_people_scope,
}

CURRENT_SCHEMA_VERSION: int = max(_MIGRATIONS_BY_VERSION)


class SchemaTooNewError(RuntimeError):
    """Live database was migrated by a newer engine than this build understands."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _installed_versions(conn: sqlite3.Connection) -> set[int]:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS hearth_schema_version (
            version INTEGER NOT NULL PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )
    return {
        int(row[0])
        for row in conn.execute("SELECT version FROM hearth_schema_version")
    }


def apply_migrations(conn: sqlite3.Connection) -> None:
    """Apply pending migrations atomically; safe to call on every open."""
    pre_migration_backup_done = False
    while True:
        installed = _installed_versions(conn)
        if installed and max(installed) > CURRENT_SCHEMA_VERSION:
            raise SchemaTooNewError(
                f"hearth.db schema version {max(installed)} is newer than this engine "
                f"(supports up to {CURRENT_SCHEMA_VERSION}); upgrade hearth-nb before starting"
            )
        pending = sorted(v for v in _MIGRATIONS_BY_VERSION if v not in installed)
        if not pending:
            unknown = {v for v in installed if v not in _MIGRATIONS_BY_VERSION}
            if unknown and max(unknown) > CURRENT_SCHEMA_VERSION:
                raise SchemaTooNewError(
                    f"hearth.db has unknown schema version(s) {sorted(unknown)}; "
                    f"upgrade hearth-nb before starting"
                )
            return

        target = pending[0]
        if not pre_migration_backup_done:
            from hearth_nb.store.backup import require_backup_before_migration

            require_backup_before_migration(conn)
            pre_migration_backup_done = True
        conn.execute("BEGIN IMMEDIATE")
        try:
            if conn.execute(
                "SELECT 1 FROM hearth_schema_version WHERE version = ?",
                (target,),
            ).fetchone():
                conn.commit()
                continue

            _MIGRATIONS_BY_VERSION[target](conn)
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
