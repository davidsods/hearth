"""HEA-105: hearth.db backup and restore (hermetic)."""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from hearth_nb.backup_schedule import reset_backup_cron_for_tests
from hearth_nb.document_memory import HearthDbStore, resolve_hearth_db_path
from hearth_nb.store.backup import (
    HEARTH_NB_BACKUP_ENABLED_ENV,
    PreMigrationBackupError,
    _TABLES_BY_MIGRATION,
    _base_backup_stamp,
    backup_root,
    list_hearth_backups,
    nb_backup_enabled,
    online_sqlite_backup,
    prune_backups,
    restore_hearth_db,
    run_backup_now,
    run_scheduled_backup,
    sqlite_integrity_ok,
)
from hearth_nb.store.db import (
    open_hearth_connection,
    resolve_backups_dir,
    reset_hearth_db_cache_for_tests,
)
from hearth_nb.store.migrate import CURRENT_SCHEMA_VERSION, _MIGRATIONS_BY_VERSION


@pytest.fixture(autouse=True)
def _reset_backup_service() -> None:
    reset_backup_cron_for_tests()
    yield
    reset_backup_cron_for_tests()


@pytest.fixture(autouse=True)
def _mock_daemon_not_running(monkeypatch: pytest.MonkeyPatch) -> None:
    import hearth_nb.store.backup as backup_mod

    monkeypatch.setattr(backup_mod, "_daemon_appears_running", lambda: False)


def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, enabled: bool) -> Path:
    data = tmp_path / "data"
    data.mkdir()
    (data / "nb").mkdir()
    db = data / "nb" / "hearth.db"
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(db))
    if enabled:
        monkeypatch.setenv("HEARTH_NB_BACKUP_ENABLED", "1")
    else:
        monkeypatch.delenv("HEARTH_NB_BACKUP_ENABLED", raising=False)
    return data


def test_flag_off_unknown_cli_and_no_backup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data = _env(monkeypatch, tmp_path, enabled=False)
    assert not nb_backup_enabled()
    env = os.environ.copy()
    env["HEARTH_DATA_DIR"] = str(data)
    env.pop("HEARTH_NB_BACKUP_ENABLED", None)
    proc = subprocess.run(
        [sys.executable, "-m", "hearth_nb", "backup"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode != 0
    assert "unknown command" in proc.stderr
    with pytest.raises(RuntimeError, match="off"):
        run_backup_now(data)


def test_restore_round_trip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    store = HearthDbStore(db)
    store.set_preference("color", "blue", source="test")
    backup = run_backup_now(data)
    store.set_preference("color", "red", source="test")
    assert store.get_preference("color").value == "red"  # type: ignore[union-attr]

    store._conn.close()  # noqa: SLF001
    reset_hearth_db_cache_for_tests()
    db.unlink()
    restore_hearth_db(data, backup.path)
    restored = HearthDbStore(db)
    assert restored.get_preference("color").value == "blue"  # type: ignore[union-attr]


def test_restore_v1_backup_migrates_to_current_schema(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.store import migrate as migrate_mod

    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    partial = {1: _MIGRATIONS_BY_VERSION[1]}
    monkeypatch.setattr(migrate_mod, "_MIGRATIONS_BY_VERSION", partial)
    monkeypatch.setattr(migrate_mod, "CURRENT_SCHEMA_VERSION", max(partial))
    reset_hearth_db_cache_for_tests()
    store = HearthDbStore(db)
    store.set_preference("era", "v1", source="test")
    backup = run_backup_now(data)
    monkeypatch.setattr(migrate_mod, "_MIGRATIONS_BY_VERSION", dict(_MIGRATIONS_BY_VERSION))
    monkeypatch.setattr(migrate_mod, "CURRENT_SCHEMA_VERSION", CURRENT_SCHEMA_VERSION)
    store._conn.close()  # noqa: SLF001
    reset_hearth_db_cache_for_tests()
    db.unlink()
    restore_hearth_db(data, backup.path)
    reset_hearth_db_cache_for_tests()
    conn = sqlite3.connect(db)
    row = conn.execute("SELECT MAX(version) FROM hearth_schema_version").fetchone()
    assert int(row[0]) == CURRENT_SCHEMA_VERSION
    conn.close()
    conn = open_hearth_connection(db)
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='thread_photos'"
    ).fetchone()
    reopened = HearthDbStore(db)
    assert reopened.get_preference("era").value == "v1"  # type: ignore[union-attr]


def test_restore_rejects_foreign_sqlite_with_only_schema_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    store = HearthDbStore(db)
    store.set_preference("keep", "live", source="test")
    fake = tmp_path / "fake-hearth.db"
    conn = sqlite3.connect(fake)
    conn.execute(
        "CREATE TABLE hearth_schema_version (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO hearth_schema_version (version, applied_at) VALUES (?, ?)", (5, "t"))
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="missing tables"):
        restore_hearth_db(data, fake)
    assert store.get_preference("keep").value == "live"  # type: ignore[union-attr]


def test_restore_refuses_when_flag_off_direct_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    store = HearthDbStore(db)
    store.set_preference("keep", "live", source="test")
    backup = run_backup_now(data)
    store.set_preference("keep", "mutated", source="test")
    monkeypatch.delenv("HEARTH_NB_BACKUP_ENABLED", raising=False)
    with pytest.raises(RuntimeError, match="off"):
        restore_hearth_db(data, backup.path)
    assert store.get_preference("keep").value == "mutated"  # type: ignore[union-attr]


def test_restore_refuses_corrupted_backup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    store = HearthDbStore(db)
    store.set_preference("k", "v", source="test")
    backup = run_backup_now(data)
    backup.path.write_bytes(b"not-sqlite")
    with pytest.raises(ValueError, match="corrupted"):
        restore_hearth_db(data, backup.path)
    assert store.get_preference("k") is not None


def test_rotation_keeps_seven_daily_and_four_weekly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    HearthDbStore(resolve_hearth_db_path(data))

    start = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)
    for offset in range(20):
        run_backup_now(data, now=start + timedelta(days=offset))

    remaining = list_hearth_backups(data)
    assert 7 <= len(remaining) <= 11
    assert any(b.backup_id.startswith("20250120") for b in remaining)


def test_backup_uses_online_api_and_integrity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    store = HearthDbStore(resolve_hearth_db_path(data))
    store.set_preference("a", "1", source="test")

    backup = run_backup_now(data)
    assert backup.path.is_file()
    assert sqlite_integrity_ok(backup.path)
    assert backup_root(data).resolve() == resolve_backups_dir(data).resolve()
    hearth_root = Path.home() / "Library" / "Application Support" / "Hearth"
    assert resolve_backups_dir(hearth_root) == hearth_root / "backups"
    assert not backup_root(data).resolve().is_relative_to(Path.home() / ".nanobot")


def test_backup_dirs_and_files_use_secure_permissions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    store = HearthDbStore(resolve_hearth_db_path(data))
    store.set_preference("perm", "check", source="test")
    backup = run_backup_now(data)
    root = backup_root(data)
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE(backup.path.stat().st_mode) == 0o600


def test_backup_while_writer_both_pass_integrity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    store = HearthDbStore(db)
    stop = threading.Event()
    errors: list[BaseException] = []

    def writer() -> None:
        n = 0
        while not stop.is_set():
            try:
                store.set_preference("counter", str(n), source="test")
                n += 1
                time.sleep(0.005)
            except BaseException as exc:
                errors.append(exc)
                return

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        backup = run_backup_now(data)
    finally:
        stop.set()
        thread.join(timeout=2)
    assert not errors
    assert sqlite_integrity_ok(db)
    assert sqlite_integrity_ok(backup.path)


def test_scheduled_backup_failure_does_not_raise(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    HearthDbStore(resolve_hearth_db_path(data))
    import hearth_nb.store.backup as backup_mod

    with patch.object(backup_mod, "run_backup_now", side_effect=RuntimeError("injected")):
        run_scheduled_backup(data)


def test_pre_migration_backup_failure_aborts_migration_when_flag_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.store.migrate import CURRENT_SCHEMA_VERSION, apply_migrations

    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    open_hearth_connection(db)
    reset_hearth_db_cache_for_tests()
    conn = sqlite3.connect(db)
    conn.execute(
        "DELETE FROM hearth_schema_version WHERE version = ?",
        (CURRENT_SCHEMA_VERSION,),
    )
    conn.commit()
    import hearth_nb.store.backup as backup_mod

    with patch.object(backup_mod, "run_backup_now", side_effect=RuntimeError("injected")):
        with pytest.raises(PreMigrationBackupError, match="migration aborted"):
            apply_migrations(conn)
    conn.close()


def test_pre_migration_backup_failure_ignored_when_flag_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.store.migrate import CURRENT_SCHEMA_VERSION, apply_migrations

    data = _env(monkeypatch, tmp_path, enabled=False)
    db = resolve_hearth_db_path(data)
    open_hearth_connection(db)
    reset_hearth_db_cache_for_tests()
    conn = sqlite3.connect(db)
    conn.execute(
        "DELETE FROM hearth_schema_version WHERE version = ?",
        (CURRENT_SCHEMA_VERSION,),
    )
    conn.commit()
    import hearth_nb.store.backup as backup_mod

    with patch.object(backup_mod, "run_backup_now", side_effect=RuntimeError("injected")):
        apply_migrations(conn)
    row = conn.execute("SELECT MAX(version) FROM hearth_schema_version").fetchone()
    assert int(row[0]) == CURRENT_SCHEMA_VERSION
    conn.close()


def test_restore_refuses_while_daemon_running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    HearthDbStore(resolve_hearth_db_path(data))
    backup = run_backup_now(data)
    import hearth_nb.store.backup as backup_mod

    with patch.object(backup_mod, "_daemon_appears_running", return_value=True):
        with pytest.raises(RuntimeError, match="daemon is running"):
            restore_hearth_db(data, backup.path)
    restore_hearth_db(data, backup.path, force=True)


def test_restore_cli_top_level(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    store = HearthDbStore(db)
    store.set_preference("cli", "v1", source="test")
    backup = run_backup_now(data)
    store.set_preference("cli", "v2", source="test")
    store._conn.close()  # noqa: SLF001
    reset_hearth_db_cache_for_tests()

    env = os.environ.copy()
    env["HEARTH_DATA_DIR"] = str(data)
    env["HEARTH_NB_BACKUP_ENABLED"] = "1"
    env["HEARTH_OLLAMA_BASE_URL"] = "http://127.0.0.1:11434/v1"
    proc = subprocess.run(
        [sys.executable, "-m", "hearth_nb", "restore", "--force", str(backup.path)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    reopened = HearthDbStore(db)
    assert reopened.get_preference("cli").value == "v1"  # type: ignore[union-attr]


def test_help_omits_backup_when_flag_off(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    env = os.environ.copy()
    env["HEARTH_DATA_DIR"] = str(data)
    env.pop(HEARTH_NB_BACKUP_ENABLED_ENV, None)
    proc = subprocess.run(
        [sys.executable, "-m", "hearth_nb", "--help"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 0
    assert "backup" not in proc.stdout
    assert "restore" not in proc.stdout


def test_restore_cli_requires_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data = _env(monkeypatch, tmp_path, enabled=False)
    env = os.environ.copy()
    env["HEARTH_DATA_DIR"] = str(data)
    env.pop("HEARTH_NB_BACKUP_ENABLED", None)
    proc = subprocess.run(
        [sys.executable, "-m", "hearth_nb", "restore", "/tmp/no-such-backup.db"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode != 0
    assert "unknown command" in proc.stderr


def test_backups_dir_tightens_existing_permissions_to_0700(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    root = backup_root(data)
    root.mkdir(mode=0o755)
    root.chmod(0o755)
    HearthDbStore(resolve_hearth_db_path(data))
    run_backup_now(data)
    assert stat.S_IMODE(root.stat().st_mode) == 0o700


def test_restore_runs_migrations_without_separate_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.store import migrate as migrate_mod

    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    partial = {1: _MIGRATIONS_BY_VERSION[1]}
    monkeypatch.setattr(migrate_mod, "_MIGRATIONS_BY_VERSION", partial)
    monkeypatch.setattr(migrate_mod, "CURRENT_SCHEMA_VERSION", max(partial))
    reset_hearth_db_cache_for_tests()
    store = HearthDbStore(db)
    store.set_preference("migrate", "check", source="test")
    backup = run_backup_now(data)
    monkeypatch.setattr(migrate_mod, "_MIGRATIONS_BY_VERSION", dict(_MIGRATIONS_BY_VERSION))
    monkeypatch.setattr(migrate_mod, "CURRENT_SCHEMA_VERSION", CURRENT_SCHEMA_VERSION)
    store._conn.close()  # noqa: SLF001
    reset_hearth_db_cache_for_tests()
    db.unlink()
    restore_hearth_db(data, backup.path)
    conn = sqlite3.connect(db)
    try:
        row = conn.execute("SELECT MAX(version) FROM hearth_schema_version").fetchone()
        assert int(row[0]) == CURRENT_SCHEMA_VERSION
    finally:
        conn.close()


def test_restore_refuses_newer_schema_than_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    store = HearthDbStore(db)
    store.set_preference("k", "v", source="test")
    backup = run_backup_now(data)
    conn = sqlite3.connect(backup.path)
    conn.execute(
        "INSERT INTO hearth_schema_version (version, applied_at) VALUES (?, ?)",
        (CURRENT_SCHEMA_VERSION + 1, "2099-01-01T00:00:00+00:00"),
    )
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="newer than this build"):
        restore_hearth_db(data, backup.path)
    assert store.get_preference("k") is not None


def test_backups_dir_refuses_dangling_symlink(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data = _env(monkeypatch, tmp_path, enabled=False)
    db = resolve_hearth_db_path(data)
    open_hearth_connection(db)
    reset_hearth_db_cache_for_tests()
    link = data / "backups"
    link.symlink_to(tmp_path / "missing-backups-target")
    assert link.is_symlink()
    assert not link.exists()
    monkeypatch.setenv("HEARTH_NB_BACKUP_ENABLED", "1")
    with pytest.raises(ValueError, match="symlink"):
        run_backup_now(data)


def test_backups_dir_refuses_symlink(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data = _env(monkeypatch, tmp_path, enabled=False)
    db = resolve_hearth_db_path(data)
    open_hearth_connection(db)
    reset_hearth_db_cache_for_tests()
    real = tmp_path / "real-backups"
    real.mkdir()
    link = data / "backups"
    link.symlink_to(real)
    monkeypatch.setenv("HEARTH_NB_BACKUP_ENABLED", "1")
    with pytest.raises(ValueError, match="symlink"):
        run_backup_now(data)


def test_backups_dir_refuses_wrong_owner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=False)
    db = resolve_hearth_db_path(data)
    open_hearth_connection(db)
    reset_hearth_db_cache_for_tests()
    root = backup_root(data)
    if not root.is_dir():
        root.mkdir(mode=0o700)
    monkeypatch.setenv("HEARTH_NB_BACKUP_ENABLED", "1")
    monkeypatch.setattr(os, "getuid", lambda: 0)
    with pytest.raises(ValueError, match="owned"):
        run_backup_now(data)


def test_diagnostics_bundle_reports_backup_summary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json
    import zipfile

    data = _env(monkeypatch, tmp_path, enabled=True)
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    HearthDbStore(resolve_hearth_db_path(data))
    run_backup_now(data)
    from hearth_nb.diagnostics import build_diagnostics_bundle

    bundle = build_diagnostics_bundle(out_dir=tmp_path / "diag-out")
    with zipfile.ZipFile(bundle) as zf:
        meta = json.loads(zf.read("meta.json"))
    assert meta["backup"]["count"] >= 1
    assert meta["backup"]["latest_backup_at"] is not None
    assert "backups_dir" not in meta["backup"]


def test_failed_online_backup_removes_dest(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import hearth_nb.store.backup as backup_mod

    data = _env(monkeypatch, tmp_path, enabled=True)
    live = resolve_hearth_db_path(data)
    HearthDbStore(live)
    calls = {"n": 0}
    real = online_sqlite_backup

    def flaky(src: Path, dest: Path, **kwargs: object) -> None:
        calls["n"] += 1
        raise RuntimeError("injected backup failure")

    monkeypatch.setattr(backup_mod, "online_sqlite_backup", flaky)
    before = list(backup_root(data).glob("hearth-*.db"))
    with pytest.raises(RuntimeError, match="injected"):
        run_backup_now(data)
    assert calls["n"] == 1
    assert list(backup_root(data).glob("hearth-*.db")) == before


def test_tables_by_migration_matches_current_schema_version() -> None:
    assert len(_TABLES_BY_MIGRATION) == CURRENT_SCHEMA_VERSION


def test_base_backup_stamp_strips_numeric_collision_suffix() -> None:
    assert _base_backup_stamp("20251209T120000Z-03") == "20251209T120000Z"


def test_restore_rejects_pre_restore_safety_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    HearthDbStore(db)
    backup = run_backup_now(data)
    restore_hearth_db(data, backup.path, force=True)
    safety = db.with_name(db.name + ".pre-restore")
    assert safety.is_file()
    with pytest.raises(ValueError, match="pre-restore"):
        restore_hearth_db(data, safety, force=True)


def test_restore_succeeds_when_live_db_corrupt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    store = HearthDbStore(db)
    store.set_preference("survive", "yes", source="test")
    backup = run_backup_now(data)
    store._conn.close()  # noqa: SLF001
    reset_hearth_db_cache_for_tests()
    db.write_bytes(b"not a sqlite database")
    restore_hearth_db(data, backup.path, force=True)
    reset_hearth_db_cache_for_tests()
    again = HearthDbStore(db)
    assert again.get_preference("survive").value == "yes"


def test_restore_rolls_back_when_post_restore_migration_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    store = HearthDbStore(db)
    store.set_preference("rollback", "me", source="test")
    backup = run_backup_now(data)
    store._conn.close()  # noqa: SLF001
    reset_hearth_db_cache_for_tests()
    import hearth_nb.store.db as db_mod

    with patch.object(db_mod, "apply_migrations", side_effect=RuntimeError("migrate failed")):
        with pytest.raises(RuntimeError, match="migrate failed"):
            restore_hearth_db(data, backup.path, force=True)
    reset_hearth_db_cache_for_tests()
    assert HearthDbStore(db).get_preference("rollback").value == "me"


def test_pre_migration_backups_exempt_from_daily_prune(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    HearthDbStore(resolve_hearth_db_path(data))
    frozen = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
    mig = run_backup_now(data, now=frozen, pre_migration=True, prune=False)
    assert mig.path.name.startswith("hearth-migration-")
    run_backup_now(data, now=frozen + timedelta(seconds=1))
    assert mig.path.is_file()
    assert list_hearth_backups(data)


def test_online_sqlite_backup_rejects_destination_symlink(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    live = resolve_hearth_db_path(data)
    HearthDbStore(live)
    dest = tmp_path / "dangling-dest.db"
    dest.symlink_to(tmp_path / "missing-target.db")
    assert dest.is_symlink()
    with pytest.raises(ValueError, match="symlink"):
        online_sqlite_backup(live, dest)


def test_first_open_skips_pre_migration_backup_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    assert not db.is_file()
    reset_hearth_db_cache_for_tests()
    open_hearth_connection(db)
    assert list(backup_root(data).glob("hearth-migration-*.db")) == []


def test_restore_rejects_symlinked_live_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    store = HearthDbStore(db)
    backup = run_backup_now(data)
    store._conn.close()  # noqa: SLF001
    reset_hearth_db_cache_for_tests()
    outside = tmp_path / "outside" / "hearth.db"
    outside.parent.mkdir(parents=True)
    shutil.copy2(db, outside)
    db.unlink()
    db.symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        restore_hearth_db(data, backup.path, force=True)


def test_restore_rejects_restore_tmp_named_backup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    HearthDbStore(db)
    backup = run_backup_now(data)
    alias = backup_root(data) / "hearth.db.restore-tmp"
    shutil.copy2(backup.path, alias)
    with pytest.raises(ValueError, match="restore-tmp"):
        restore_hearth_db(data, alias, force=True)


def test_restore_does_not_tighten_nb_directory_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    nb_dir = db.parent
    nb_dir.mkdir(parents=True, exist_ok=True)
    HearthDbStore(db)
    nb_dir.chmod(0o755)
    backup = run_backup_now(data)
    restore_hearth_db(data, backup.path, force=True)
    assert stat.S_IMODE(nb_dir.stat().st_mode) == 0o755


def test_prune_backups_weekly_retention_handles_collision_suffix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    HearthDbStore(resolve_hearth_db_path(data))
    root = backup_root(data)
    root.mkdir(parents=True, exist_ok=True)
    week_a = root / "hearth-20250601T100000Z-01.db"
    week_b = root / "hearth-20250608T100000Z.db"
    shutil.copy2(resolve_hearth_db_path(data), week_a)
    shutil.copy2(resolve_hearth_db_path(data), week_b)
    prune_backups(data, now=datetime(2025, 6, 15, 12, 0, 0, tzinfo=UTC))
    assert week_a.is_file()
    assert week_b.is_file()