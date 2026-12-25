"""Online backup and restore for ``hearth.db`` (HEA-105, stdlib sqlite3 only)."""

from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
import stat
import threading
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from hearth_nb.flags import flag_env_value
from hearth_nb.store.db import resolve_backups_dir, resolve_hearth_db_path
from hearth_nb.store.migrate import CURRENT_SCHEMA_VERSION

logger = logging.getLogger(__name__)

HEARTH_NB_BACKUP_ENABLED_ENV = "HEARTH_NB_BACKUP_ENABLED"
# Cumulative Hearth-owned tables per ``hearth_schema_version`` (m0001..m0005).
_M0001_TABLES: frozenset[str] = frozenset(
    {
        "thread_documents",
        "preferences",
        "action_journal",
        "undo_turn_log",
        "pending_approvals",
        "reminders",
        "list_items",
        "briefing_schedule",
        "skills",
        "skill_allowlist",
    }
)
_M0002_TABLES: frozenset[str] = frozenset(
    {"notes", "notes_fts", "people", "pending_notebook_confirmations"}
)
_M0003_TABLES: frozenset[str] = frozenset({"approvals"})
_M0004_TABLES: frozenset[str] = frozenset(
    {
        "storage_meta",
        "sessions",
        "messages",
        "checkpoints",
        "pending_inputs",
        "history_heads",
        "history_turns",
        "history_entries",
        "session_archives",
    }
)
_M0005_TABLES: frozenset[str] = frozenset({"thread_photos"})
_M0006_TABLES: frozenset[str] = frozenset({"research_turn_cache"})
_M0007_TABLES: frozenset[str] = frozenset({"important_dates"})
_M0008_TABLES: frozenset[str] = frozenset({"file_organize_by_approval"})
_M0009_TABLES: frozenset[str] = frozenset({"scheduled_jobs"})
_M0010_TABLES: frozenset[str] = frozenset({"reminder_recurrence"})
_TABLES_BY_MIGRATION: tuple[frozenset[str], ...] = (
    _M0001_TABLES,
    _M0002_TABLES,
    _M0003_TABLES,
    _M0004_TABLES,
    _M0005_TABLES,
    _M0006_TABLES,
    _M0007_TABLES,
    _M0008_TABLES,
    _M0009_TABLES,
    _M0010_TABLES,
    frozenset(),  # m0011 adds columns to existing tables.
    frozenset(),  # m0012 adds columns to scheduled_jobs.
    frozenset(),  # m0013 adds Contacts scope to people.
)
_BACKUP_NAME_RE = re.compile(r"^hearth-(\d{8}T\d{6}Z(?:-\d{2})?)\.db$")
_MIGRATION_BACKUP_NAME_RE = re.compile(r"^hearth-migration-(\d{8}T\d{6}Z(?:-\d{2})?)\.db$")
_DAILY_KEEP = 7
_WEEKLY_KEEP = 4
_PRE_RESTORE_SUFFIX = ".pre-restore"
_RESTORE_TMP_SUFFIX = ".restore-tmp"


class PreMigrationBackupError(RuntimeError):
    """Pre-migration backup is required but could not be completed."""


def nb_backup_enabled() -> bool:
    return flag_env_value(HEARTH_NB_BACKUP_ENABLED_ENV)


# Back-compat alias used by existing call sites.
backup_enabled = nb_backup_enabled


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC).replace(microsecond=0)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC, microsecond=0)
    return now.astimezone(UTC).replace(microsecond=0)


def backup_root(data_dir: Path) -> Path:
    return resolve_backups_dir(data_dir)


def _chmod_secure_dir(path: Path) -> None:
    path.chmod(stat.S_IRWXU)


def _chmod_secure_file(path: Path) -> None:
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def _secure_mkdir_p(directory: Path) -> None:
    directory = directory.expanduser().resolve()
    if directory.is_dir():
        return
    parent = directory.parent
    if parent != directory and not parent.is_dir():
        _prepare_backups_directory(parent)
    directory.mkdir(mode=0o700)
    _chmod_secure_dir(directory)


def _reject_symlink_destination(path: Path) -> Path:
    """Reject symlinks (including dangling) at a backup path."""
    expanded = path.expanduser()
    if expanded.is_symlink() or os.path.islink(expanded):
        raise ValueError(f"refusing backup destination symlink: {expanded}")
    return expanded


def _prepare_backups_directory(directory: Path) -> None:
    """Ensure ``backups/`` exists with mode 0700 and is owned by the current user."""
    expanded = _reject_symlink_destination(directory)
    try:
        resolved = expanded.resolve()
    except OSError:
        if expanded.is_symlink() or os.path.islink(expanded):
            raise ValueError(f"refusing backup destination symlink: {expanded}") from None
        resolved = expanded
    if resolved.is_symlink() or os.path.islink(resolved):
        raise ValueError(f"refusing backup destination symlink: {resolved}")
    uid = os.getuid()
    if resolved.is_dir():
        stat_info = resolved.stat()
        if stat_info.st_uid != uid:
            raise ValueError(
                f"refusing backups directory not owned by current user: {resolved}"
            )
        if stat.S_IMODE(stat_info.st_mode) != stat.S_IRWXU:
            _chmod_secure_dir(resolved)
        return
    parent = resolved.parent
    if parent != resolved and not parent.is_dir():
        _prepare_backups_directory(parent)
    resolved.mkdir(mode=0o700)
    _chmod_secure_dir(resolved)


def _reject_nanobot(path: Path) -> None:
    home_nb = (Path.home() / ".nanobot").resolve()
    try:
        if path.resolve().is_relative_to(home_nb):
            raise ValueError("backups must not use ~/.nanobot")
    except ValueError as exc:
        if str(exc).startswith("backups must not"):
            raise


def _resolved_live_db_path(data_dir: Path) -> Path:
    """Resolve live ``hearth.db``; reject symlinks and paths outside ``data_dir``."""
    root = Path(data_dir).expanduser().resolve()
    live = resolve_hearth_db_path(root).expanduser()
    if live.is_symlink() or os.path.islink(live):
        raise ValueError("refusing: live hearth.db path is a symlink")
    try:
        resolved = live.resolve()
    except OSError as exc:
        raise ValueError(f"refusing: cannot resolve live hearth.db path: {live}") from exc
    _reject_nanobot(resolved)
    try:
        if not resolved.is_relative_to(root):
            raise ValueError("refusing: live hearth.db resolves outside HEARTH_DATA_DIR")
    except ValueError as exc:
        if str(exc).startswith("refusing:"):
            raise
        raise ValueError("refusing: live hearth.db resolves outside HEARTH_DATA_DIR") from exc
    return resolved


def _live_db_path(data_dir: Path) -> Path:
    path = _resolved_live_db_path(data_dir)
    if not path.is_file():
        raise FileNotFoundError(f"hearth.db not found at {path}")
    return path


def _dest_parent_is_backups_dir(dest: Path, data_dir: Path | None) -> bool:
    if data_dir is None:
        return False
    root = Path(data_dir).expanduser().resolve()
    backups = backup_root(root).resolve()
    try:
        return dest.expanduser().resolve().parent == backups
    except OSError:
        return False


def _base_backup_stamp(backup_id: str) -> str:
    match = re.match(r"^(\d{8}T\d{6}Z)", backup_id)
    return match.group(1) if match else backup_id


def _allocate_backup_dest(
    root: Path, moment: datetime, *, pre_migration: bool = False
) -> tuple[Path, str]:
    stamp = _utc_now(moment).strftime("%Y%m%dT%H%M%SZ")
    name_prefix = "hearth-migration-" if pre_migration else "hearth-"
    for suffix in ("",) + tuple(f"-{n:02d}" for n in range(1, 100)):
        backup_id = f"{stamp}{suffix}"
        dest = backup_root(root) / f"{name_prefix}{backup_id}.db"
        if dest.is_symlink() or os.path.islink(dest):
            raise ValueError(f"refusing backup destination symlink: {dest}")
        if not dest.exists():
            return dest, backup_id
    raise RuntimeError(f"too many backups in the same second under {backup_root(root)}")


def sqlite_integrity_ok(path: Path) -> bool:
    try:
        conn = sqlite3.connect(f"file:{path.expanduser().resolve()}?mode=ro", uri=True)
    except sqlite3.Error:
        return False
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
    except sqlite3.Error:
        return False
    finally:
        conn.close()
    return bool(row) and str(row[0]).lower() == "ok"


def online_sqlite_backup(src: Path, dest: Path, *, data_dir: Path | None = None) -> None:
    """Copy ``src`` to ``dest`` with SQLite's online backup API."""
    _reject_nanobot(src)
    _reject_nanobot(dest)
    dest_path = _reject_symlink_destination(Path(dest).expanduser())
    if _dest_parent_is_backups_dir(dest_path, data_dir):
        _prepare_backups_directory(dest_path.parent)
    if dest_path.exists() or dest_path.is_symlink() or os.path.islink(dest_path):
        dest_path.unlink()
    src_uri = f"file:{src.expanduser().resolve()}?mode=ro"
    src_conn: sqlite3.Connection | None = None
    dest_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(src_uri, uri=True)
        dest_conn = sqlite3.connect(dest_path)
        src_conn.backup(dest_conn)
        dest_conn.commit()
        _chmod_secure_file(dest_path)
    except Exception:
        dest_path.unlink(missing_ok=True)
        raise
    finally:
        if dest_conn is not None:
            dest_conn.close()
        if src_conn is not None:
            src_conn.close()


def _open_backup_db(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path.expanduser().resolve()}?mode=ro", uri=True)


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table', 'virtual')"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _read_max_schema_version(conn: sqlite3.Connection) -> int | None:
    if "hearth_schema_version" not in _table_names(conn):
        return None
    max_row = conn.execute("SELECT MAX(version) FROM hearth_schema_version").fetchone()
    if max_row is None or max_row[0] is None:
        return 0
    return int(max_row[0])


def required_tables_for_schema_version(version: int) -> frozenset[str]:
    """Tables that must exist in a backup stamped with ``hearth_schema_version`` = *version*."""
    if version < 1 or version > len(_TABLES_BY_MIGRATION):
        raise ValueError(f"unsupported hearth schema version for restore: {version}")
    required: set[str] = {"hearth_schema_version"}
    for idx in range(version):
        required.update(_TABLES_BY_MIGRATION[idx])
    return frozenset(required)


def _reject_restore_source_path(live: Path, src: Path) -> None:
    live_resolved = live.expanduser().resolve()
    src_resolved = src.expanduser().resolve()
    safety = live_resolved.with_name(live_resolved.name + _PRE_RESTORE_SUFFIX)
    staging = live_resolved.with_name(live_resolved.name + _RESTORE_TMP_SUFFIX)
    if src_resolved == live_resolved:
        raise ValueError("refusing restore: source is the live hearth.db")
    if src_resolved == safety:
        raise ValueError(
            "refusing restore: source is the pre-restore safety copy; copy it to another path first"
        )
    if src_resolved == staging:
        raise ValueError(
            "refusing restore: source is the restore staging file; copy it to another path first"
        )
    if src_resolved.name.endswith(_PRE_RESTORE_SUFFIX):
        raise ValueError("refusing restore from a .pre-restore safety file")
    if src_resolved.name.endswith(_RESTORE_TMP_SUFFIX):
        raise ValueError("refusing restore from a .restore-tmp staging file")


def validate_hearth_backup_file(path: Path) -> None:
    resolved = path.expanduser().resolve()
    if resolved.name.endswith(_PRE_RESTORE_SUFFIX):
        raise ValueError("refusing restore from a .pre-restore safety file")
    if resolved.name.endswith(_RESTORE_TMP_SUFFIX):
        raise ValueError("refusing restore from a .restore-tmp staging file")
    if not resolved.is_file():
        raise ValueError(f"backup file not found: {path}")
    if not sqlite_integrity_ok(resolved):
        raise ValueError(f"refusing corrupted backup file {path}")
    try:
        conn = _open_backup_db(resolved)
    except sqlite3.Error as exc:
        raise ValueError(f"refusing backup: cannot open {path}") from exc
    try:
        tables = _table_names(conn)
        version = _read_max_schema_version(conn)
        if version is None:
            raise ValueError("refusing backup: not a Hearth hearth.db (missing hearth_schema_version)")
        if version < 1:
            raise ValueError("refusing backup: invalid hearth schema version")
        if version > CURRENT_SCHEMA_VERSION:
            raise ValueError(
                f"refusing backup: schema version {version} is newer than this build "
                f"(supports up to {CURRENT_SCHEMA_VERSION}); upgrade hearth-nb first"
            )
        try:
            required = required_tables_for_schema_version(version)
        except ValueError as exc:
            raise ValueError(f"refusing backup: {exc}") from exc
        missing = sorted(required - tables)
        if missing:
            raise ValueError(
                f"refusing backup: not a Hearth hearth.db at schema v{version} "
                f"(missing tables: {', '.join(missing)})"
            )
    except sqlite3.Error as exc:
        raise ValueError(f"refusing backup: cannot read schema from {path}") from exc
    finally:
        conn.close()


@dataclass(frozen=True)
class HearthBackup:
    backup_id: str
    created_at: str
    path: Path


def backup_status(data_dir: Path, *, include_backups_dir: bool = True) -> dict[str, object]:
    """Latest backup timestamp and count for doctor / diagnostics (no file contents)."""
    rows = list_hearth_backups(data_dir)
    latest = rows[0].created_at if rows else None
    out: dict[str, object] = {
        "enabled": nb_backup_enabled(),
        "count": len(rows),
        "latest_backup_at": latest,
    }
    if include_backups_dir:
        out["backups_dir"] = str(backup_root(data_dir))
    return out


def list_hearth_backups(data_dir: Path) -> list[HearthBackup]:
    root = backup_root(Path(data_dir).expanduser().resolve())
    if not root.is_dir():
        return []
    out: list[HearthBackup] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_file():
            continue
        match = _BACKUP_NAME_RE.match(entry.name)
        if match is None:
            match = _MIGRATION_BACKUP_NAME_RE.match(entry.name)
        if not match:
            continue
        bid = match.group(1)
        out.append(HearthBackup(bid, bid, entry))
    out.sort(key=lambda b: b.backup_id, reverse=True)
    return out


def prune_backups(data_dir: Path, *, now: datetime | None = None) -> None:
    moment = _utc_now(now)
    sets = list_hearth_backups(data_dir)
    if not sets:
        return
    keep: set[str] = set()

    daily_dates: list[date] = []
    cursor = moment.date()
    for _ in range(_DAILY_KEEP):
        daily_dates.append(cursor)
        cursor -= timedelta(days=1)

    for day in daily_dates:
        day_prefix = day.strftime("%Y%m%d")
        candidates = [s for s in sets if _base_backup_stamp(s.backup_id).startswith(day_prefix)]
        if candidates:
            keep.add(max(candidates, key=lambda s: s.backup_id).backup_id)

    week_keys: list[tuple[int, int]] = []
    week_cursor = moment.date()
    for _ in range(_WEEKLY_KEEP):
        iso = week_cursor.isocalendar()
        week_keys.append((iso.year, iso.week))
        week_cursor -= timedelta(days=7)

    for year, week in week_keys:
        candidates: list[HearthBackup] = []
        for s in sets:
            try:
                when = datetime.strptime(_base_backup_stamp(s.backup_id), "%Y%m%dT%H%M%SZ").replace(
                    tzinfo=UTC
                )
            except ValueError:
                continue
            iso = when.date().isocalendar()
            if (iso.year, iso.week) == (year, week):
                candidates.append(s)
        if candidates:
            keep.add(max(candidates, key=lambda x: x.backup_id).backup_id)

    for s in sets:
        if s.backup_id not in keep and not _MIGRATION_BACKUP_NAME_RE.match(s.path.name):
            s.path.unlink(missing_ok=True)


def run_backup_now(
    data_dir: Path,
    *,
    now: datetime | None = None,
    require_flag: bool = True,
    prune: bool = True,
    pre_migration: bool = False,
) -> HearthBackup:
    """Snapshot ``hearth.db`` into ``$HEARTH_DATA_DIR/backups/``."""
    if require_flag and not nb_backup_enabled():
        raise RuntimeError("HEARTH_NB_BACKUP_ENABLED is off")
    moment = _utc_now(now)
    root = Path(data_dir).expanduser().resolve()
    _reject_nanobot(root)
    live = _live_db_path(root)
    _prepare_backups_directory(backup_root(root))
    dest, bid = _allocate_backup_dest(root, moment, pre_migration=pre_migration)
    try:
        online_sqlite_backup(live, dest, data_dir=root)
        if not sqlite_integrity_ok(dest):
            raise RuntimeError("backup failed integrity check")
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    if prune:
        prune_backups(root, now=moment)
    created = moment.isoformat()
    backup = HearthBackup(bid, created, dest)
    logger.info("hearth-nb backup completed id=%s path=%s", bid, dest)
    return backup


def run_scheduled_backup(data_dir: Path) -> None:
    """Daily cron entry: log failures, never raise to callers."""
    try:
        run_backup_now(data_dir)
    except Exception:
        logger.exception("scheduled hearth-nb backup failed")


def _daemon_appears_running() -> bool:
    from hearth_nb.status_cli import read_launchd_snapshot

    snap = read_launchd_snapshot()
    if snap.pid is None or snap.pid <= 0:
        return False
    try:
        os.kill(snap.pid, 0)
    except OSError:
        return False
    return True


def _sqlite_sidecar_paths(db: Path) -> tuple[Path, Path]:
    return db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")


def _wal_checkpoint_truncate(live: Path) -> None:
    live_path = live.expanduser().resolve()
    if not live_path.is_file():
        return
    try:
        conn = sqlite3.connect(f"file:{live_path}?mode=rw", uri=True)
    except sqlite3.Error:
        return
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    except sqlite3.Error:
        return
    finally:
        conn.close()


def _remove_sqlite_sidecars(db: Path) -> None:
    wal, shm = _sqlite_sidecar_paths(db)
    wal.unlink(missing_ok=True)
    shm.unlink(missing_ok=True)


def _copy_sqlite_file_and_sidecars(src: Path, dest: Path) -> None:
    if dest.is_symlink() or os.path.islink(dest):
        raise ValueError(f"refusing backup destination symlink: {dest}")
    if dest.exists():
        dest.unlink()
    shutil.copy2(src, dest)
    _chmod_secure_file(dest)
    for suffix in ("-wal", "-shm"):
        side = src.with_name(src.name + suffix)
        if side.is_file():
            out = dest.with_name(dest.name + suffix)
            if out.exists() or out.is_symlink() or os.path.islink(out):
                out.unlink()
            shutil.copy2(side, out)
            _chmod_secure_file(out)


def _backup_live_to_pre_restore(live: Path) -> Path:
    safety = live.with_name(live.name + _PRE_RESTORE_SUFFIX)
    if safety.is_symlink() or os.path.islink(safety):
        raise ValueError(f"refusing backup destination symlink: {safety}")
    if live.is_file() and sqlite_integrity_ok(live):
        try:
            online_sqlite_backup(live, safety)
            if sqlite_integrity_ok(safety):
                return safety
        except (OSError, sqlite3.Error, ValueError):
            logger.warning("online pre-restore backup failed; falling back to file copy", exc_info=True)
    if not live.is_file():
        raise FileNotFoundError(f"hearth.db not found at {live}")
    _copy_sqlite_file_and_sidecars(live, safety)
    return safety


def _restore_live_from_safety(safety: Path, live: Path) -> None:
    if safety.is_file() and sqlite_integrity_ok(safety):
        try:
            online_sqlite_backup(safety, live)
            _remove_sqlite_sidecars(live)
            return
        except (OSError, sqlite3.Error, ValueError):
            logger.warning("online rollback from .pre-restore failed; falling back to file copy", exc_info=True)
    _copy_sqlite_file_and_sidecars(safety, live)
    _remove_sqlite_sidecars(live)


def restore_hearth_db(
    data_dir: Path,
    backup_file: Path | str,
    *,
    force: bool = False,
) -> Path:
    """Restore ``hearth.db`` from a backup file; keeps the prior db as ``.pre-restore``."""
    if not nb_backup_enabled():
        raise RuntimeError("HEARTH_NB_BACKUP_ENABLED is off")
    if not force and _daemon_appears_running():
        raise RuntimeError(
            "refusing restore while hearth-nb daemon is running; stop com.hearth.nb-test / "
            "com.hearth.nb or pass --force"
        )
    root = Path(data_dir).expanduser().resolve()
    _reject_nanobot(root)
    live = _resolved_live_db_path(root)
    src = Path(backup_file).expanduser().resolve()
    _reject_restore_source_path(live, src)
    validate_hearth_backup_file(src)
    live.parent.mkdir(parents=True, exist_ok=True)

    safety: Path | None = None
    staged: Path | None = None
    from hearth_nb.store.db import (
        drop_hearth_db_handle,
        open_hearth_connection,
        reset_hearth_db_connection_cache,
    )

    try:
        if live.is_file():
            safety = _backup_live_to_pre_restore(live)
        staged = live.with_name(live.name + _RESTORE_TMP_SUFFIX)
        if staged.is_symlink() or os.path.islink(staged):
            raise ValueError(f"refusing backup destination symlink: {staged}")
        if staged.exists():
            staged.unlink()
        online_sqlite_backup(src, staged, data_dir=root)
        if not sqlite_integrity_ok(staged):
            raise ValueError("restored copy failed integrity check")
        _wal_checkpoint_truncate(live)
        _remove_sqlite_sidecars(live)
        os.replace(staged, live)
        staged = None
        _remove_sqlite_sidecars(live)
        drop_hearth_db_handle(live)
        open_hearth_connection(live)
    except Exception:
        reset_hearth_db_connection_cache()
        if staged is not None and staged.is_file():
            staged.unlink(missing_ok=True)
        if safety is not None and safety.is_file():
            try:
                if live.is_file():
                    _restore_live_from_safety(safety, live)
                else:
                    _copy_sqlite_file_and_sidecars(safety, live)
            except OSError:
                logger.exception("rollback from .pre-restore failed")
        raise

    logger.info("hearth-nb restore completed from %s", src)
    return src


def _data_dir_from_conn(conn: sqlite3.Connection) -> Path | None:
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
    except sqlite3.Error:
        return None
    if not row or not row[2]:
        return None
    db_path = Path(str(row[2])).expanduser().resolve()
    if db_path.parent.name == "nb":
        return db_path.parent.parent
    return db_path.parent


_BACKUP_LOCK = threading.Lock()


def require_backup_before_migration(conn: sqlite3.Connection) -> None:
    """When backup is enabled, snapshot hearth.db before schema migrations or abort."""
    if not nb_backup_enabled():
        return
    from hearth_nb.store.migrate import _installed_versions

    if not _installed_versions(conn):
        return
    data_dir = _data_dir_from_conn(conn)
    if data_dir is None:
        logger.error("pre-migration backup failed: could not resolve hearth.db path")
        raise PreMigrationBackupError(
            "pre-migration backup failed; migration aborted (could not resolve hearth.db path)"
        )
    with _BACKUP_LOCK:
        try:
            run_backup_now(data_dir, require_flag=True, prune=False, pre_migration=True)
        except Exception as exc:
            logger.error("pre-migration hearth.db backup failed: %s", exc)
            raise PreMigrationBackupError(
                "pre-migration backup failed; migration aborted"
            ) from exc
