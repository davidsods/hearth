"""Local SQLite backup and restore for hearth-nb (HEA-105, stdlib sqlite3 only)."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from hearth_nb.document_memory import resolve_hearth_db_path

logger = logging.getLogger(__name__)

HEARTH_NB_BACKUP_ENABLED_ENV = "HEARTH_NB_BACKUP_ENABLED"
_MANIFEST = "manifest.json"
_BACKUP_ID_RE = re.compile(r"^\d{8}T\d{6}Z$")
_DAILY_KEEP = 7
_WEEKLY_KEEP = 4


def backup_enabled() -> bool:
    raw = (os.environ.get(HEARTH_NB_BACKUP_ENABLED_ENV) or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC).replace(microsecond=0)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC, microsecond=0)
    return now.astimezone(UTC).replace(microsecond=0)


def backup_root(data_dir: Path) -> Path:
    return Path(data_dir).expanduser().resolve() / "backups"


def _chmod_secure_dir(path: Path) -> None:
    path.chmod(stat.S_IRWXU)


def _chmod_secure_file(path: Path) -> None:
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def _ensure_backup_dir(path: Path) -> None:
    _secure_mkdir_p(path)


def _secure_mkdir_p(directory: Path) -> None:
    """Create missing directories under backup/staging paths with mode 0700.

    Pre-existing directories are left unchanged (no chmod).
    """
    directory = directory.expanduser().resolve()
    if directory.is_dir():
        return
    parent = directory.parent
    if parent != directory and not parent.is_dir():
        _secure_mkdir_p(parent)
    directory.mkdir(mode=0o700)
    _chmod_secure_dir(directory)


def _ensure_parent_dir(directory: Path) -> None:
    """Ensure ``directory`` exists without altering permissions on existing parents."""
    directory = directory.expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)


def _sqlite_sidecar_paths(db: Path) -> tuple[Path, Path]:
    return db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")


def _copy_sidecar_if_exists(src_sidecar: Path, dest_path: Path) -> Path | None:
    if not src_sidecar.is_file():
        return None
    _secure_mkdir_p(dest_path.parent)
    shutil.copy2(src_sidecar, dest_path)
    _chmod_secure_file(dest_path)
    return dest_path


def _wal_checkpoint_truncate(live: Path) -> None:
    """Flush WAL into the main db file when the live database opens cleanly."""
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


def _restore_sidecars_from_safety(live: Path, safety_wal: Path | None, safety_shm: Path | None) -> None:
    live_wal, live_shm = _sqlite_sidecar_paths(live)
    if safety_wal is not None and safety_wal.is_file():
        shutil.copy2(safety_wal, live_wal)
        _chmod_secure_file(live_wal)
    else:
        live_wal.unlink(missing_ok=True)
    if safety_shm is not None and safety_shm.is_file():
        shutil.copy2(safety_shm, live_shm)
        _chmod_secure_file(live_shm)
    else:
        live_shm.unlink(missing_ok=True)


def _unlink_restore_safety_artifacts(
    safety: Path | None,
    safety_wal: Path | None,
    safety_shm: Path | None,
) -> None:
    for path in (safety, safety_wal, safety_shm):
        if path is not None:
            path.unlink(missing_ok=True)


def _reject_unsafe_rel_str(rel_str: str) -> Path:
    if not rel_str or rel_str != rel_str.strip():
        raise ValueError(f"invalid backup path {rel_str!r}")
    rel = Path(rel_str)
    if rel.is_absolute():
        raise ValueError(f"backup path must be relative: {rel_str!r}")
    if ".." in rel.parts:
        raise ValueError(f"backup path must not contain ..: {rel_str!r}")
    return rel


def _resolve_under(root: Path, rel: Path) -> Path:
    root_resolved = root.resolve()
    candidate = root_resolved.joinpath(*rel.parts)
    resolved = candidate.resolve(strict=False)
    try:
        if not resolved.is_relative_to(root_resolved):
            raise ValueError(f"path escapes allowed directory: {rel.as_posix()}")
    except ValueError as exc:
        if str(exc).startswith("path escapes"):
            raise
        raise ValueError(f"path escapes allowed directory: {rel.as_posix()}") from exc
    return resolved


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


def _reject_nanobot(path: Path) -> None:
    home_nb = (Path.home() / ".nanobot").resolve()
    try:
        if path.resolve().is_relative_to(home_nb):
            raise ValueError("backups must not use ~/.nanobot")
    except ValueError as exc:
        if str(exc).startswith("backups must not"):
            raise
        # path resolution can fail on missing files; not under home_nb.
        return


def discover_sqlite_store_paths(data_dir: Path) -> list[tuple[Path, Path]]:
    """Return ``(absolute_path, path_relative_to_data_dir)`` for every nb SQLite store."""
    root = Path(data_dir).expanduser().resolve()
    _reject_nanobot(root)
    nb = root / "nb"
    seen: set[Path] = set()
    out: list[tuple[Path, Path]] = []

    def _add(abs_path: Path, rel: Path) -> None:
        if not abs_path.is_file():
            return
        resolved = abs_path.resolve()
        if resolved in seen:
            return
        _reject_nanobot(resolved)
        seen.add(resolved)
        out.append((resolved, rel))

    hearth = resolve_hearth_db_path(root).expanduser().resolve()
    try:
        hearth_rel = hearth.relative_to(root)
    except ValueError:
        hearth_rel = Path("_hearth_db") / hearth.name
    _add(hearth, hearth_rel)

    if nb.is_dir():
        for candidate in sorted(nb.rglob("*.db")):
            if "backups" in candidate.parts:
                continue
            _add(candidate, candidate.relative_to(root))
        sessions = nb / "thread-history" / "sessions.sqlite3"
        if sessions.is_file():
            _add(sessions, sessions.relative_to(root))

    traces = root / "traces.db"
    _add(traces, traces.relative_to(root))

    return sorted(out, key=lambda pair: str(pair[1]))


def sqlite_integrity_ok(path: Path) -> bool:
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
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
    _secure_mkdir_p(dest.parent)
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


@dataclass(frozen=True)
class BackupSet:
    backup_id: str
    created_at: str
    root: Path
    files: tuple[str, ...]


def _backup_id_for(when: datetime) -> str:
    return when.strftime("%Y%m%dT%H%M%SZ")


def _load_manifest(path: Path) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("backup manifest must be an object")
    return data


def _write_manifest(path: Path, *, created_at: str, files: Sequence[str]) -> None:
    path.write_text(
        json.dumps({"created_at": created_at, "files": list(files)}, indent=2, sort_keys=True)
        + "\n",
        encoding="utf-8",
    )
    _chmod_secure_file(path)


def run_backup_now(data_dir: Path, *, now: datetime | None = None) -> BackupSet:
    """Snapshot every discovered SQLite store under ``data_dir/backups/<id>/``."""
    if not backup_enabled():
        raise RuntimeError("HEARTH_NB_BACKUP_ENABLED is off")
    moment = _utc_now(now)
    root = Path(data_dir).expanduser().resolve()
    _reject_nanobot(root)
    targets = discover_sqlite_store_paths(root)
    bid = _backup_id_for(moment)
    _ensure_backup_dir(backup_root(root))
    dest_root = backup_root(root) / bid
    if dest_root.exists():
        raise RuntimeError(f"backup id already exists: {bid}")
    dest_root.mkdir(mode=0o700, exist_ok=False)
    _chmod_secure_dir(dest_root)
    rel_files: list[str] = []
    try:
        for abs_path, rel in targets:
            out_file = dest_root / rel
            online_sqlite_backup(abs_path, out_file)
            if not sqlite_integrity_ok(out_file):
                raise RuntimeError(f"backup failed integrity check for {rel}")
            rel_files.append(rel.as_posix())
    except Exception:
        shutil.rmtree(dest_root, ignore_errors=True)
        raise
    created = moment.isoformat()
    _write_manifest(dest_root / _MANIFEST, created_at=created, files=rel_files)
    prune_backups(root, now=moment)
    backup = BackupSet(bid, created, dest_root, tuple(rel_files))
    logger.info("hearth-nb backup completed id=%s files=%d", bid, len(rel_files))
    return backup


def list_backups(data_dir: Path) -> list[BackupSet]:
    if not backup_enabled():
        return []
    root = backup_root(Path(data_dir).expanduser().resolve())
    if not root.is_dir():
        return []
    out: list[BackupSet] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or not _BACKUP_ID_RE.match(entry.name):
            continue
        manifest = entry / _MANIFEST
        if not manifest.is_file():
            continue
        try:
            data = _load_manifest(manifest)
            created = str(data.get("created_at", ""))
            files_raw = data.get("files", [])
            files = tuple(str(x) for x in files_raw) if isinstance(files_raw, list) else ()
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        out.append(BackupSet(entry.name, created, entry, files))
    out.sort(key=lambda b: b.backup_id, reverse=True)
    return out


def _resolve_backup_id(data_dir: Path, token: str) -> BackupSet:
    token = token.strip()
    if not token:
        raise ValueError("backup id is required")
    matches = [b for b in list_backups(data_dir) if b.backup_id == token or b.backup_id.startswith(token)]
    if not matches:
        raise ValueError(f"no backup matches {token!r}")
    if len(matches) > 1:
        raise ValueError(f"backup id {token!r} is ambiguous")
    return matches[0]


@dataclass
class _RestoreStep:
    rel_str: str
    src: Path
    live: Path
    tmp: Path
    safety: Path | None
    safety_wal: Path | None = None
    safety_shm: Path | None = None


@dataclass
class _SwappedStep:
    live: Path
    safety: Path | None
    safety_wal: Path | None
    safety_shm: Path | None


def restore_backup(
    data_dir: Path,
    backup_id: str,
    *,
    now: datetime | None = None,
    force: bool = False,
) -> BackupSet:
    """Restore SQLite stores from a local backup set.

    On success, pre-restore safety copies (``*.pre-restore-<stamp>`` and matching
    ``-wal``/``-shm`` sidecars) are removed. Failed restores roll live files and
    any WAL sidecars back from those safety copies when possible.
    """
    if not backup_enabled():
        raise RuntimeError("HEARTH_NB_BACKUP_ENABLED is off")
    if not force and _daemon_appears_running():
        raise RuntimeError(
            "refusing restore while hearth-nb daemon is running; stop the daemon or pass --force"
        )
    moment = _utc_now(now)
    root = Path(data_dir).expanduser().resolve()
    _reject_nanobot(root)
    chosen = _resolve_backup_id(root, backup_id)
    backup_dir = chosen.root.resolve()
    stamp = moment.strftime("%Y%m%dT%H%M%SZ")

    steps: list[_RestoreStep] = []
    for rel_str in chosen.files:
        rel = _reject_unsafe_rel_str(rel_str)
        src = _resolve_under(backup_dir, rel)
        live = _resolve_under(root, rel)
        if not src.is_file():
            raise ValueError(f"backup is missing {rel_str}")
        if not sqlite_integrity_ok(src):
            raise ValueError(f"refusing corrupted backup file {rel_str}")
        tmp = live.parent / f"{live.name}.restore-tmp-{stamp}"
        if tmp.resolve(strict=False) == live:
            raise ValueError(f"invalid restore staging path for {rel_str}")
        safety = live.with_name(f"{live.name}.pre-restore-{stamp}") if live.is_file() else None
        steps.append(_RestoreStep(rel_str, src, live, tmp, safety))

    staged: list[Path] = []
    swapped: list[_SwappedStep] = []
    try:
        for step in steps:
            _ensure_parent_dir(step.live.parent)
            online_sqlite_backup(step.src, step.tmp)
            staged.append(step.tmp)
            if not sqlite_integrity_ok(step.tmp):
                raise ValueError(f"restored copy failed integrity check for {step.rel_str}")
        for step in steps:
            if step.safety is None:
                continue
            online_sqlite_backup(step.live, step.safety)
            live_wal, live_shm = _sqlite_sidecar_paths(step.live)
            if live_wal.is_file():
                step.safety_wal = step.live.parent / f"{step.live.name}.pre-restore-{stamp}-wal"
                _copy_sidecar_if_exists(live_wal, step.safety_wal)
            if live_shm.is_file():
                step.safety_shm = step.live.parent / f"{step.live.name}.pre-restore-{stamp}-shm"
                _copy_sidecar_if_exists(live_shm, step.safety_shm)
        for step in steps:
            _wal_checkpoint_truncate(step.live)
            _remove_sqlite_sidecars(step.live)
            os.replace(step.tmp, step.live)
            _remove_sqlite_sidecars(step.live)
            staged.remove(step.tmp)
            swapped.append(
                _SwappedStep(
                    live=step.live,
                    safety=step.safety,
                    safety_wal=step.safety_wal,
                    safety_shm=step.safety_shm,
                )
            )
    except Exception:
        for item in reversed(swapped):
            if item.safety is not None and item.safety.is_file():
                online_sqlite_backup(item.safety, item.live)
            _restore_sidecars_from_safety(item.live, item.safety_wal, item.safety_shm)
        for step in steps:
            _unlink_restore_safety_artifacts(step.safety, step.safety_wal, step.safety_shm)
        for path in staged:
            path.unlink(missing_ok=True)
        raise

    for step in steps:
        _unlink_restore_safety_artifacts(step.safety, step.safety_wal, step.safety_shm)
    logger.info("hearth-nb restore completed from id=%s", chosen.backup_id)
    return chosen


def prune_backups(data_dir: Path, *, now: datetime | None = None) -> None:
    moment = _utc_now(now)
    root = backup_root(Path(data_dir).expanduser().resolve())
    if not root.is_dir():
        return
    sets = list_backups(Path(data_dir).expanduser().resolve())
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
        candidates: list[BackupSet] = []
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
            shutil.rmtree(s.root, ignore_errors=True)