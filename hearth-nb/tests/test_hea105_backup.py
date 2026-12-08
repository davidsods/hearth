"""HEA-105: local SQLite backup and restore (hermetic)."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from hearth_nb.backup_schedule import reset_backup_cron_for_tests
from hearth_nb.document_memory import HearthDbStore, resolve_hearth_db_path
from hearth_nb.local_backup import (
    HEARTH_NB_BACKUP_ENABLED_ENV,
    backup_enabled,
    backup_root,
    list_backups,
    online_sqlite_backup,
    restore_backup,
    run_backup_now,
    sqlite_integrity_ok,
)


@pytest.fixture(autouse=True)
def _reset_backup_service() -> None:
    reset_backup_cron_for_tests()
    yield
    reset_backup_cron_for_tests()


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
    import os

    data = _env(monkeypatch, tmp_path, enabled=False)
    assert not backup_enabled()
    env = os.environ.copy()
    env["HEARTH_DATA_DIR"] = str(data)
    env.pop("HEARTH_NB_BACKUP_ENABLED", None)
    proc = subprocess.run(
        [sys.executable, "-m", "hearth_nb", "backup", "list"],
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
    assert store.get_preference("color") is not None

    backup = run_backup_now(data)
    store.set_preference("color", "red", source="test")
    assert store.get_preference("color").value == "red"  # type: ignore[union-attr]

    store._conn.close()  # noqa: SLF001
    db.unlink()
    restore_backup(data, backup.backup_id)
    restored = HearthDbStore(db)
    assert restored.get_preference("color").value == "blue"  # type: ignore[union-attr]


def test_restore_refuses_corrupted_backup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    store = HearthDbStore(db)
    store.set_preference("k", "v", source="test")
    backup = run_backup_now(data)
    corrupt = backup.root / "nb" / "hearth.db"
    corrupt.write_bytes(b"not-sqlite")
    with pytest.raises(ValueError, match="corrupted"):
        restore_backup(data, backup.backup_id)
    assert store.get_preference("k") is not None


def test_rotation_keeps_seven_daily_and_four_weekly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    HearthDbStore(db)

    start = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)
    for offset in range(20):
        run_backup_now(data, now=start + timedelta(days=offset))

    remaining = list_backups(data)
    assert 7 <= len(remaining) <= 11
    assert any(b.backup_id.startswith("20250120") for b in remaining)


def test_backup_uses_online_api_and_integrity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    prefs = data / "nb" / "preferences.db"
    conn = sqlite3.connect(prefs)
    conn.execute(
        "CREATE TABLE prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO prefs VALUES ('a', '1')")
    conn.commit()
    conn.close()

    backup = run_backup_now(data)
    copy = backup.root / "nb" / "preferences.db"
    assert copy.is_file()
    assert sqlite_integrity_ok(copy)
    assert not backup_root(data).resolve().is_relative_to(Path.home() / ".nanobot")


def test_backup_set_dir_is_0700_when_backups_parent_already_exists_0755(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    backups_parent = data / "backups"
    backups_parent.mkdir(mode=0o755)
    backups_parent.chmod(0o755)
    store = HearthDbStore(resolve_hearth_db_path(data))
    store.set_preference("k", "v", source="test")
    backup = run_backup_now(data)
    assert stat.S_IMODE(backup.root.stat().st_mode) == 0o700


def test_wal_checkpoint_skips_missing_live_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import hearth_nb.local_backup as lb_mod

    missing = tmp_path / "nb" / "hearth.db"
    missing.parent.mkdir(parents=True)
    assert not missing.is_file()
    lb_mod._wal_checkpoint_truncate(missing)
    assert not missing.is_file()


def test_backup_dirs_and_files_use_secure_permissions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    nb_dir = data / "nb"
    nb_dir.chmod(0o755)
    store = HearthDbStore(resolve_hearth_db_path(data))
    store.set_preference("perm", "check", source="test")
    backup = run_backup_now(data)
    assert stat.S_IMODE(backup.root.stat().st_mode) == 0o700
    for path in backup.root.rglob("*"):
        mode = stat.S_IMODE(path.stat().st_mode)
        if path.is_dir():
            assert mode == 0o700, path
        else:
            assert mode == 0o600, path
    store.set_preference("perm", "changed", source="test")
    restore_backup(data, backup.backup_id)
    assert stat.S_IMODE(nb_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE(backup_root(data).stat().st_mode) == 0o700


def test_restore_wal_checkpoint_before_removing_sidecars(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import hearth_nb.local_backup as lb_mod

    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    store = HearthDbStore(db)
    store._conn.execute("PRAGMA journal_mode=WAL")  # noqa: SLF001
    store.set_preference("ckpt", "v1", source="test")
    backup = run_backup_now(data)
    store.set_preference("ckpt", "v2", source="test")
    store._conn.commit()  # noqa: SLF001
    store._conn.close()  # noqa: SLF001

    checkpoint_calls: list[Path] = []
    real_checkpoint = lb_mod._wal_checkpoint_truncate

    def recording_checkpoint(live: Path) -> None:
        checkpoint_calls.append(live.resolve())
        real_checkpoint(live)

    with patch.object(lb_mod, "_wal_checkpoint_truncate", side_effect=recording_checkpoint):
        restore_backup(data, backup.backup_id)

    assert checkpoint_calls == [db.resolve()]
    reopened = HearthDbStore(db)
    assert reopened.get_preference("ckpt").value == "v1"  # type: ignore[union-attr]


def test_restore_wal_mode_does_not_replay_stale_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    store = HearthDbStore(db)
    store._conn.execute("PRAGMA journal_mode=WAL")  # noqa: SLF001
    store._conn.commit()  # noqa: SLF001
    store.set_preference("wal-key", "blue", source="test")
    backup = run_backup_now(data)
    store.set_preference("wal-key", "red", source="test")
    store._conn.commit()  # noqa: SLF001
    wal_path = db.with_name(db.name + "-wal")
    assert wal_path.is_file()
    store._conn.close()  # noqa: SLF001

    restore_backup(data, backup.backup_id)

    assert not wal_path.is_file()
    reopened = HearthDbStore(db)
    assert reopened.get_preference("wal-key").value == "blue"  # type: ignore[union-attr]


def test_restore_refuses_tampered_manifest_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    db = resolve_hearth_db_path(data)
    store = HearthDbStore(db)
    store.set_preference("k", "live", source="test")
    backup = run_backup_now(data)
    manifest_path = backup.root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"] = list(manifest["files"]) + ["../../evil.db"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="escapes|\\.\\."):
        restore_backup(data, backup.backup_id)

    assert store.get_preference("k") is not None
    assert store.get_preference("k").value == "live"  # type: ignore[union-attr]


def test_restore_multi_db_rolls_back_when_swap_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    hearth = resolve_hearth_db_path(data)
    store = HearthDbStore(hearth)
    store.set_preference("color", "blue", source="test")

    prefs = data / "nb" / "preferences.db"
    conn = sqlite3.connect(prefs)
    conn.execute("CREATE TABLE prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO prefs VALUES ('a', 'blue')")
    conn.commit()
    conn.close()

    backup = run_backup_now(data)
    store.set_preference("color", "red", source="test")
    conn = sqlite3.connect(prefs)
    conn.execute("UPDATE prefs SET value='red' WHERE key='a'")
    conn.commit()
    conn.close()

    calls = {"n": 0}

    def fake_replace(src: os.PathLike[str] | str, dest: os.PathLike[str] | str) -> None:
        calls["n"] += 1
        if calls["n"] >= 2:
            raise OSError("injected swap failure")
        os.replace(src, dest)

    with patch("hearth_nb.local_backup.os.replace", side_effect=fake_replace):
        with pytest.raises(OSError, match="injected"):
            restore_backup(data, backup.backup_id)

    assert store.get_preference("color").value == "red"  # type: ignore[union-attr]
    conn = sqlite3.connect(prefs)
    row = conn.execute("SELECT value FROM prefs WHERE key='a'").fetchone()
    conn.close()
    assert row is not None and row[0] == "red"


def test_restore_refuses_while_daemon_running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _env(monkeypatch, tmp_path, enabled=True)
    HearthDbStore(resolve_hearth_db_path(data))
    backup = run_backup_now(data)
    with patch("hearth_nb.local_backup._daemon_appears_running", return_value=True):
        with pytest.raises(RuntimeError, match="daemon is running"):
            restore_backup(data, backup.backup_id)
    restore_backup(data, backup.backup_id, force=True)


def test_run_backup_now_cleans_dest_root_on_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import hearth_nb.local_backup as lb_mod

    data = _env(monkeypatch, tmp_path, enabled=True)
    HearthDbStore(resolve_hearth_db_path(data))
    prefs = data / "nb" / "preferences.db"
    conn = sqlite3.connect(prefs)
    conn.execute("CREATE TABLE prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.commit()
    conn.close()

    calls = {"n": 0}
    real_online = online_sqlite_backup

    def flaky_online(src: Path, dest: Path) -> None:
        calls["n"] += 1
        if calls["n"] >= 2:
            raise RuntimeError("injected backup failure")
        real_online(src, dest)

    monkeypatch.setattr(lb_mod, "online_sqlite_backup", flaky_online)
    with pytest.raises(RuntimeError, match="injected"):
        run_backup_now(data)
    assert list(backup_root(data).iterdir()) == []


def test_help_omits_backup_when_flag_off(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import os as os_mod

    data = tmp_path / "data"
    data.mkdir()
    env = os_mod.environ.copy()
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