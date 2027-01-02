"""HEA-817 Mac chat controls for confirmed reminders."""

import asyncio
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

from test_hea506_mac_workspace import ROOT, requires_swift, workspace_guards, workspace_host


def test_confirmed_reminder_controls_preserve_chat_scope_and_delivery(tmp_path, monkeypatch):
    from hearth_nb_dev.eval.mac_checks_fixture import replay_reminder_controls

    @dataclass
    class Settings:
        data_dir: Path
        ollama_base_url: str = "http://localhost:1"
        ollama_model: str = "synthetic"
        ollama_num_ctx: int = 4096

    for key in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    case = yaml.safe_load((ROOT / "evals/features/hea817-confirmed-reminder-controls.yaml").read_text())["cases"][0]
    asyncio.run(replay_reminder_controls(tmp_path, case["metadata"]["mac_reminder_controls"], Settings(tmp_path)))


@requires_swift
@pytest.mark.timeout(255)  # The workspace fixture compiles the native harness.
def test_typed_reminder_controls_stay_in_saved_macos_chats(workspace_host, tmp_path):
    _, binary, guards = workspace_host
    sources = [str(ROOT / project / "src") for project in ("hearth-nb", "hearth-nb-dev")]
    from hearth_nb_dev.eval.mac_checks_fixture import seed_confirmed_reminders

    support = tmp_path / "profile"
    data = support / "data"
    data.mkdir(parents=True)
    db = data / "hearth.db"
    other = "3C5C8020-4EF6-43E4-84BA-46661E61B9F4"
    with closing(sqlite3.connect(db)) as conn, conn:
        seed_confirmed_reminders(conn, other, "water the basil", "stretch wrists")
    # The scheduler's snapshot format is exercised separately by the delivery replay.
    due_id, due_text = "first/reminder-2030-01-10", "Reminder: water the basil"
    snapshot = tmp_path / "due.json"
    snapshot.write_text(json.dumps({"checks": [], "updates": [{"id": due_id, "chat": "first", "text": due_text}]}))

    run = subprocess.run([
        str(binary), "weekday-reminder", str(support), str(guards), sys.executable,
        str(snapshot), due_id, due_text, other,
    ], capture_output=True, text=True, timeout=40, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "PYTHONPATH": ":".join(sources),
        "HEARTH_DATA_DIR": str(data), "HEARTH_HEARTH_DB": str(db), "HEARTH_NB_MAC_CHECKS_ENABLED": "1",
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:1/v1",
    })
    assert run.returncode == 0, run.stderr
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT chat FROM mac_weekday_reminders").fetchall() == []


def test_hea839_typed_weekday_reminder_lifecycle(tmp_path, monkeypatch):
    from hearth_nb_dev.eval.mac_checks_fixture import replay_typed_reminder

    for key in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    case = yaml.safe_load((ROOT / "evals/features/hea839-typed-weekday-reminders.yaml").read_text())["cases"][0]
    @dataclass
    class Settings:
        data_dir: Path
        ollama_base_url: str = "http://localhost:1"
        ollama_model: str = "synthetic"
        ollama_num_ctx: int = 4096

    settings = Settings(tmp_path)
    asyncio.run(replay_typed_reminder(tmp_path, case["metadata"]["mac_typed_reminder"], settings))

@requires_swift
@pytest.mark.timeout(255)  # Builds the native workspace harness.
def test_hea839_saved_reply_controls_typed_reminder_approval(workspace_host, tmp_path):
    _, binary, guards = workspace_host
    support = tmp_path / "profile"
    data = support / "data"
    data.mkdir(parents=True)
    db = data / "hearth.db"
    sources = [str(ROOT / project / "src") for project in ("hearth-nb", "hearth-nb-dev")]
    run = subprocess.run([
        str(binary), "typed-weekday-reminder", str(support), str(guards), sys.executable,
    ], capture_output=True, text=True, timeout=60, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "PYTHONPATH": ":".join(sources),
        "HEARTH_DATA_DIR": str(data), "HEARTH_HEARTH_DB": str(db), "HEARTH_NB_MAC_CHECKS_ENABLED": "1",
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:1/v1",
    })
    assert run.returncode == 0, run.stderr
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT chat FROM mac_weekday_reminders").fetchall() == []
