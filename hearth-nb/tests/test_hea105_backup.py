"""HEA-105: local SQLite backup and restore (hermetic)."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hearth_nb.backup_schedule import reset_backup_cron_for_tests
from hearth_nb.document_memory import HearthDbStore, resolve_hearth_db_path
from hearth_nb.local_backup import (
    backup_enabled,
    backup_root,
    list_backups,
    prune_backups,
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