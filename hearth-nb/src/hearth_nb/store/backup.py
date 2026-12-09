"""Online backup and restore for ``hearth.db`` (HEA-105, stdlib sqlite3 only)."""

from __future__ import annotations

import logging
import os
import re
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
_TABLES_BY_MIGRATION: tuple[frozenset[str], ...] = (
    _M0001_TABLES,
    _M0002_TABLES,
    _M0003_TABLES,
    _M0004_TABLES,
    _M0005_TABLES,
)
_BACKUP_NAME_RE = re.compile(r"^hearth-(\d{8}T\d{6}Z(?:-\d{2})?)\.db$")
_DAILY_KEEP = 7
_WEEKLY_KEEP = 4
_PRE_RESTORE_SUFFIX = ".pre-restore"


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


def _live_db_path(data_dir: Path) -> Path:
    path = resolve_hearth_db_path(data_dir).expanduser().resolve()
    _reject_nanobot(path)
    if not path.is_file():
        raise FileNotFoundError(f"hearth.db not found at {path}")
    return path


def _allocate_backup_dest(root: Path, moment: datetime) -> tuple[Path, str]:
    stamp = _utc_now(moment).strftime("%Y%m%dT%H%M%SZ")
    for suffix in ("",) + tuple(f"-{n:02d}" for n in range(1, 100)):
        backup_id = f"{stamp}{suffix}"
        dest = backup_root(root) / f"hearth-{backup_id}.db"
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


def online_sqlite_backup(src: Path, dest: Path) -> None:
    """Copy ``src`` to ``dest`` with SQLite's online backup API."""
    _reject_nanobot(src)
    _reject_nanobot(dest)
    dest = dest.expanduser().resolve()
    _prepare_backups_directory(dest.parent)
    if dest.is_symlink() or os.path.islink(dest):
        raise ValueError(f"refusing backup destination symlink: {dest}")
    if dest.exists():
        dest.unlink()
    src_uri = f"file:{src.expanduser().resolve()}?mode=ro"
    src_conn: sqlite3.Connection | None = None
    dest_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(src_uri, uri=True)
        dest_conn = sqlite3.connect(dest)
        src_conn.backup(dest_conn)
        dest_conn.commit()
        _chmod_secure_file(dest)
    except Exception:
        dest.unlink(missing_ok=True)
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


def validate_hearth_backup_file(path: Path) -> None:
    resolved = path.expanduser().resolve()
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


def backup_status(data_dir: Path) -> dict[str, object]:
    """Latest backup timestamp and count for doctor / diagnostics (no file contents)."""
    rows = list_hearth_backups(data_dir)
    latest = rows[0].created_at if rows else None
    return {
        "enabled": nb_backup_enabled(),
        "count": len(rows),
        "latest_backup_at": latest,
        "backups_dir": str(backup_root(data_dir)),
    }


def list_hearth_backups(data_dir: Path) -> list[HearthBackup]:
    root = backup_root(Path(data_dir).expanduser().resolve())
    if not root.is_dir():
        return []
    out: list[HearthBackup] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_file():
            continue
        match = _BACKUP_NAME_RE.match(entry.name)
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
        candidates = [s for s in sets if s.backup_id.startswith(day_prefix)]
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
                when = datetime.strptime(s.backup_id, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
            except ValueError:
                continue
            iso = when.date().isocalendar()
            if (iso.year, iso.week) == (year, week):
                candidates.append(s)
        if candidates:
            keep.add(max(candidates, key=lambda x: x.backup_id).backup_id)

    for s in sets:
        if s.backup_id not in keep:
            s.path.unlink(missing_ok=True)


def run_backup_now(
    data_dir: Path,
    *,
    now: datetime | None = None,
    require_flag: bool = True,
) -> HearthBackup:
    """Snapshot ``hearth.db`` into ``$HEARTH_DATA_DIR/backups/``."""
    if require_flag and not nb_backup_enabled():
        raise RuntimeError("HEARTH_NB_BACKUP_ENABLED is off")
    moment = _utc_now(now)
    root = Path(data_dir).expanduser().resolve()
    _reject_nanobot(root)
    live = _live_db_path(root)
    _prepare_backups_directory(backup_root(root))
    dest, bid = _allocate_backup_dest(root, moment)
    try:
        online_sqlite_backup(live, dest)
        if not sqlite_integrity_ok(dest):
            raise RuntimeError("backup failed integrity check")
    except Exception:
        dest.unlink(missing_ok=True)
        raise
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


def _backup_live_to_pre_restore(live: Path) -> Path:
    safety = live.with_name(live.name + _PRE_RESTORE_SUFFIX)
    online_sqlite_backup(live, safety)
    if not sqlite_integrity_ok(safety):
        safety.unlink(missing_ok=True)
        raise RuntimeError("pre-restore safety copy failed integrity check")
    return safety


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
    src = Path(backup_file).expanduser().resolve()
    validate_hearth_backup_file(src)
    live = resolve_hearth_db_path(root).expanduser().resolve()
    live.parent.mkdir(parents=True, exist_ok=True)

    safety: Path | None = None
    staged: Path | None = None
    try:
        if live.is_file():
            safety = _backup_live_to_pre_restore(live)
        staged = live.parent / f"{live.name}.restore-tmp"
        if staged.exists():
            staged.unlink()
        online_sqlite_backup(src, staged)
        if not sqlite_integrity_ok(staged):
            raise ValueError("restored copy failed integrity check")
        _wal_checkpoint_truncate(live)
        _remove_sqlite_sidecars(live)
        os.replace(staged, live)
        staged = None
        _remove_sqlite_sidecars(live)
        from hearth_nb.store.db import drop_hearth_db_handle

        drop_hearth_db_handle(live)
    except Exception:
        if staged is not None and staged.is_file():
            staged.unlink(missing_ok=True)
        if safety is not None and safety.is_file() and live.is_file():
            try:
                online_sqlite_backup(safety, live)
            except sqlite3.Error:
                logger.exception("rollback from .pre-restore failed")
        raise

    from hearth_nb.store.db import open_hearth_connection

    open_hearth_connection(live)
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
    data_dir = _data_dir_from_conn(conn)
    if data_dir is None:
        logger.error("pre-migration backup failed: could not resolve hearth.db path")
        raise PreMigrationBackupError(
            "pre-migration backup failed; migration aborted (could not resolve hearth.db path)"
        )
    with _BACKUP_LOCK:
        try:
            run_backup_now(data_dir, require_flag=True)
        except Exception as exc:
            logger.error("pre-migration hearth.db backup failed: %s", exc)
            raise PreMigrationBackupError(
                "pre-migration backup failed; migration aborted"
            ) from exc