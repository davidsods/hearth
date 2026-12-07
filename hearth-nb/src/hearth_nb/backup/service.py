"""SQLite online backup into a timestamped bundle under the nb state dir."""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hearth_nb.document_memory import resolve_hearth_db_path
from hearth_nb.tracing import TRACES_DB_NAME

logger = logging.getLogger(__name__)

_BACKUP_LOCK = threading.Lock()

DAILY_KEEP = 7
WEEKLY_KEEP = 4


@dataclass(frozen=True)
class BackupBundle:
    """One backup snapshot directory."""

    directory: Path
    created_at: datetime

    @property
    def manifest_path(self) -> Path:
        return self.directory / "manifest.json"


def nb_backup_enabled() -> bool:
    raw = (os.environ.get("HEARTH_NB_BACKUP_ENABLED") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def resolve_backups_root(data_dir: Path) -> Path:
    override = os.environ.get("HEARTH_NB_BACKUPS_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(data_dir) / "nb" / "backups"


def inventory_sqlite_paths(data_dir: Path) -> list[Path]:
    """Known nb SQLite stores that exist under ``data_dir`` (never ``~/.nanobot``)."""
    data_dir = Path(data_dir)
    nb = data_dir / "nb"
    candidates: list[Path] = [
        resolve_hearth_db_path(data_dir),
        nb / "preferences.db",
        nb / "reminders.db",
        nb / "skills.db",
        nb / "approvals.db",
        data_dir / TRACES_DB_NAME,
    ]
    found: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        if path.is_file():
            key = str(path.resolve())
            if key not in seen:
                seen.add(key)
                found.append(path.resolve())
    if nb.is_dir():
        for path in sorted(nb.glob("*.db")):
            key = str(path.resolve())
            if key not in seen:
                seen.add(key)
                found.append(path.resolve())
    return sorted(found)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _stamp(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H%M%SZ")


def _backup_one_sqlite(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    src_uri = f"file:{src.resolve()}?mode=ro"
    src_conn = sqlite3.connect(src_uri, uri=True, timeout=60.0)
    try:
        dst_conn = sqlite3.connect(str(dst), timeout=60.0)
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def integrity_check(path: Path) -> str:
    conn = sqlite3.connect(str(path), timeout=30.0)
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        return str(row[0]) if row else "integrity_check failed"
    finally:
        conn.close()


def run_backup(
    data_dir: Path,
    *,
    now: datetime | None = None,
    label: str | None = None,
) -> BackupBundle:
    """Copy every inventoried SQLite file into a new bundle; prune retention."""
    if not nb_backup_enabled():
        raise RuntimeError("HEARTH_NB_BACKUP_ENABLED is off")
    data_dir = Path(data_dir)
    created = now or _utc_now()
    root = resolve_backups_root(data_dir)
    bundle_dir = root / (label or _stamp(created))
    with _BACKUP_LOCK:
        bundle_dir.mkdir(parents=True, exist_ok=False)
        entries: list[dict[str, str]] = []
        for src in inventory_sqlite_paths(data_dir):
            rel = _relative_to_data_dir(src, data_dir)
            dst = bundle_dir / rel
            _backup_one_sqlite(src, dst)
            entries.append({"relative": rel, "source": str(src)})
        manifest = {
            "created_at": created.isoformat(),
            "files": entries,
        }
        bundle_dir.joinpath("manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        prune_backups(root, now=created)
    logger.info("hearth-nb backup wrote %s (%d files)", bundle_dir, len(entries))
    return BackupBundle(directory=bundle_dir, created_at=created)


def _relative_to_data_dir(path: Path, data_dir: Path) -> str:
    try:
        return str(path.resolve().relative_to(data_dir.resolve()))
    except ValueError:
        return path.name


def prune_backups(backups_root: Path, *, now: datetime) -> None:
    """Keep the newest backup per day for ``DAILY_KEEP`` days and per week for ``WEEKLY_KEEP`` weeks."""
    backups_root = Path(backups_root)
    if not backups_root.is_dir():
        return
    bundles: list[tuple[datetime, Path]] = []
    for child in backups_root.iterdir():
        if not child.is_dir():
            continue
        manifest = child / "manifest.json"
        if manifest.is_file():
            try:
                payload = json.loads(manifest.read_text(encoding="utf-8"))
                created = datetime.fromisoformat(str(payload["created_at"]))
            except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                continue
        else:
            try:
                created = datetime.strptime(child.name, "%Y-%m-%dT%H%M%SZ").replace(
                    tzinfo=timezone.utc
                )
            except ValueError:
                continue
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        bundles.append((created, child))
    if not bundles:
        return
    bundles.sort(key=lambda item: item[0])

    keep: set[Path] = set()
    by_day: dict[str, tuple[datetime, Path]] = {}
    for created, path in bundles:
        day = created.date().isoformat()
        prev = by_day.get(day)
        if prev is None or created >= prev[0]:
            by_day[day] = (created, path)
    daily_days = sorted(by_day.keys())[-DAILY_KEEP:]
    for day in daily_days:
        keep.add(by_day[day][1])

    daily_cutoff = now - timedelta(days=DAILY_KEEP)
    weekly_cutoff = now - timedelta(weeks=WEEKLY_KEEP)
    by_week: dict[tuple[int, int], tuple[datetime, Path]] = {}
    for created, path in bundles:
        if path in keep or created >= daily_cutoff:
            continue
        if created < weekly_cutoff:
            continue
        iso = created.isocalendar()
        week_key = (iso.year, iso.week)
        prev = by_week.get(week_key)
        if prev is None or created >= prev[0]:
            by_week[week_key] = (created, path)
    for _key, (_created, path) in sorted(by_week.items()):
        keep.add(path)

    for _created, path in bundles:
        if path not in keep:
            shutil.rmtree(path, ignore_errors=True)


def resolve_restore_bundle(data_dir: Path, backup_arg: str | None) -> Path:
    root = resolve_backups_root(data_dir)
    if backup_arg:
        candidate = Path(backup_arg).expanduser()
        if candidate.is_dir():
            return candidate.resolve()
        under = root / backup_arg
        if under.is_dir():
            return under.resolve()
        raise FileNotFoundError(f"Backup not found: {backup_arg}")
    if not root.is_dir():
        raise FileNotFoundError("No backups directory yet")
    latest: tuple[datetime, Path] | None = None
    for child in root.iterdir():
        if not child.is_dir():
            continue
        manifest = child / "manifest.json"
        if not manifest.is_file():
            continue
        try:
            payload = json.loads(manifest.read_text(encoding="utf-8"))
            created = datetime.fromisoformat(str(payload["created_at"]))
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            continue
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if latest is None or created > latest[0]:
            latest = (created, child)
    if latest is None:
        raise FileNotFoundError("No backup bundles found")
    return latest[1].resolve()


def run_restore(data_dir: Path, backup_dir: Path) -> str:
    """Verify bundle, swap each SQLite file atomically; caller restarts the daemon."""
    if not nb_backup_enabled():
        raise RuntimeError("HEARTH_NB_BACKUP_ENABLED is off")
    data_dir = Path(data_dir).resolve()
    backup_dir = Path(backup_dir).resolve()
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing manifest in {backup_dir}")
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = payload.get("files") or []
    if not files:
        raise ValueError("Backup manifest lists no files")

    restored: list[str] = []
    with _BACKUP_LOCK:
        for entry in files:
            rel = str(entry.get("relative") or "").strip()
            if not rel or ".." in Path(rel).parts:
                raise ValueError(f"Invalid manifest path: {rel!r}")
            src = backup_dir / rel
            if not src.is_file():
                raise FileNotFoundError(f"Missing file in bundle: {rel}")
            check = integrity_check(src)
            if check.lower() != "ok":
                raise RuntimeError(f"integrity_check failed for {rel}: {check}")
            target = data_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            _atomic_replace_file(src, target)
            restored.append(rel)
    logger.info("hearth-nb restore from %s (%d files)", backup_dir, len(restored))
    return (
        f"Restored {len(restored)} database file(s) from {backup_dir.name}. "
        "Restart the Hearth daemon so every connection reloads the restored data."
    )


def _atomic_replace_file(src: Path, target: Path) -> None:
    staging = target.with_name(f"{target.name}.restore-staging")
    if staging.exists():
        staging.unlink()
    shutil.copy2(src, staging)
    check = integrity_check(staging)
    if check.lower() != "ok":
        staging.unlink(missing_ok=True)
        raise RuntimeError(f"staging integrity_check failed for {target.name}: {check}")
    pre_swap = target.with_name(f"{target.name}.pre-restore")
    if target.exists():
        if pre_swap.exists():
            pre_swap.unlink()
        os.replace(target, pre_swap)
    os.replace(staging, target)


def maybe_backup_before_schema_migration(data_dir: Path) -> None:
    """No-op when disabled; used before nb schema migrations when they exist."""
    if not nb_backup_enabled():
        return
    try:
        run_backup(data_dir, label=f"{_stamp(_utc_now())}-pre-migration")
    except Exception:
        logger.exception("pre-migration backup failed")