"""Hermetic backup / restore tests (HEA-105)."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.app import HearthSettings
from hearth_nb.backup.routing import (
    user_message_requests_backup,
    user_message_requests_restore_from_backup,
)
from hearth_nb.backup.service import (
    inventory_sqlite_paths,
    nb_backup_enabled,
    prune_backups,
    resolve_backups_root,
    run_backup,
    run_restore,
)
from hearth_nb.backup.turn import try_backup_turn
from hearth_nb.document_memory import HearthDbStore
from hearth_nb.intent_router import TurnIntent, classify_turn_intent


@pytest.fixture(autouse=True)
def _clear_backup_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_BACKUP_ENABLED", raising=False)


def _settings(data_dir: Path) -> HearthSettings:
    return HearthSettings(
        data_dir=data_dir,
        ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="test",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
    )


def test_routing_phrases() -> None:
    assert user_message_requests_backup("back up Hearth")
    assert user_message_requests_restore_from_backup("restore from backup")


def test_flag_off_no_intent_change(monkeypatch: pytest.MonkeyPatch) -> None:
    assert not nb_backup_enabled()
    assert classify_turn_intent("back up Hearth") == TurnIntent.QUESTION_NO_TOOLS


def test_backup_while_writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_BACKUP_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BACKUPS_DIR", str(tmp_path / "backups"))
    store = HearthDbStore(tmp_path / "nb" / "hearth.db")
    store.set_preference("seed", "one", source="user")
    stop = threading.Event()

    def writer() -> None:
        i = 0
        while not stop.is_set():
            store.set_preference("counter", str(i), source="user")
            i += 1
            time.sleep(0.002)

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        bundle = run_backup(tmp_path)
        assert bundle.directory.is_dir()
        backed = bundle.directory / "nb" / "hearth.db"
        assert backed.is_file()
        conn = sqlite3.connect(str(backed))
        try:
            row = conn.execute(
                "SELECT value FROM preferences WHERE key='seed'"
            ).fetchone()
            assert row is not None and row[0] == "one"
            check = conn.execute("PRAGMA integrity_check").fetchone()
            assert check and str(check[0]).lower() == "ok"
        finally:
            conn.close()
    finally:
        stop.set()
        thread.join(timeout=2)


def test_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_BACKUP_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BACKUPS_DIR", str(tmp_path / "backups"))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "nb" / "hearth.db"))
    store = HearthDbStore(tmp_path / "nb" / "hearth.db")
    store.set_preference("color", "teal", source="user")
    bundle = run_backup(tmp_path)
    with sqlite3.connect(store.path) as conn:
        conn.execute("DELETE FROM preferences")
        conn.commit()
    run_restore(tmp_path, bundle.directory)
    import hearth_nb.document_memory as dm

    dm._STORES.clear()
    store = HearthDbStore(tmp_path / "nb" / "hearth.db")
    restored = store.get_preference("color")
    assert restored is not None
    assert restored.value == "teal"


def test_retention_prune(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "backups"
    root.mkdir()
    now = datetime(2026, 3, 15, 12, 0, tzinfo=timezone.utc)

    def make_bundle(day_offset: int, name: str) -> Path:
        created = now - timedelta(days=day_offset)
        d = root / name
        d.mkdir()
        manifest = {
            "created_at": created.isoformat(),
            "files": [{"relative": "nb/hearth.db", "source": "/x"}],
        }
        (d / "manifest.json").write_text(__import__("json").dumps(manifest), encoding="utf-8")
        return d

    keep_recent = [make_bundle(i, f"d{i}") for i in range(7)]
    old_daily = make_bundle(8, "old-daily")
    old_week = make_bundle(20, "old-week")
    ancient = make_bundle(80, "ancient")

    prune_backups(root, now=now)

    for path in keep_recent:
        assert path.exists()
    assert not ancient.exists()
    assert old_daily.exists() or old_week.exists()


def test_failed_backup_chat_does_not_block_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_BACKUP_ENABLED", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    settings = _settings(tmp_path)
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))

    with mock.patch("hearth_nb.backup.turn.run_backup", side_effect=OSError("disk full")):
        setup = try_backup_turn(
            "back up Hearth",
            settings=settings,
            approval_gate=gate,
            chat_id="1",
        )
    assert setup.early_reply is not None
    assert "could not complete the backup" in setup.early_reply.lower()


def test_restore_denied_leaves_db_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_BACKUP_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BACKUPS_DIR", str(tmp_path / "backups"))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "nb" / "hearth.db"))
    store = HearthDbStore(tmp_path / "nb" / "hearth.db")
    store.set_preference("keep", "yes", source="user")
    bundle = run_backup(tmp_path)
    store.set_preference("keep", "no", source="user")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))
    settings = _settings(tmp_path)
    setup = try_backup_turn(
        "restore from backup",
        settings=settings,
        approval_gate=gate,
        chat_id="chat-1",
    )
    assert setup.early_reply is not None
    assert "approval" in setup.early_reply.lower()
    declined = gate.handle_user_reply("chat-1", "no")
    assert declined is not None
    assert store.get_preference("keep") is not None
    assert store.get_preference("keep").value == "no"
    assert bundle.directory.exists()


def test_inventory_lists_existing_dbs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "nb" / "hearth.db"))
    HearthDbStore(tmp_path / "nb" / "hearth.db")
    (tmp_path / "nb" / "reminders.db").write_bytes(b"")
    paths = inventory_sqlite_paths(tmp_path)
    assert any(p.name == "hearth.db" for p in paths)
    assert any(p.name == "reminders.db" for p in paths)


def test_intent_when_flag_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_BACKUP_ENABLED", "1")
    assert classify_turn_intent("back up Hearth") == TurnIntent.BACKUP
    assert classify_turn_intent("restore from backup") == TurnIntent.BACKUP_RESTORE


def test_resolve_backups_dir_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom = tmp_path / "custom-backups"
    monkeypatch.setenv("HEARTH_NB_BACKUPS_DIR", str(custom))
    assert resolve_backups_root(tmp_path) == custom.resolve()