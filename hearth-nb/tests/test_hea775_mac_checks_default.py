"""Exercise starter activation with default settings at the Mac helper CLI."""

import json
import os
import subprocess
import sys
from pathlib import Path

import hearth_nb


def test_mac_checks_default_allows_only_explicit_starter_activation_and_pause(tmp_path):
    env = {
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path),
        "PATH": os.defpath,
        "PYTHONPATH": str(Path(hearth_nb.__file__).resolve().parents[1]),
        "HEARTH_DATA_DIR": str(tmp_path),
        "HEARTH_HEARTH_DB": str(tmp_path / "hearth.db"),
        "HEARTH_NB_CONNECTION_SCOPES": "1",
        "HEARTH_USER_TIMEZONE": "America/New_York",
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:11434/v1",
    }
    scopes = tmp_path / "connection-scopes.json"
    scopes.write_text(json.dumps({
        "starterPreviewChat": "origin", "calendar": {"id": "synthetic", "label": "Work"},
    }))
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}

    def action(name, *, chat="origin", **fields):
        return subprocess.run(
            [sys.executable, "-m", "hearth_nb", "mac-check"],
            input=json.dumps({"action": name, "chat": chat, **fields}),
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=20,
        )

    choice = {"suggestion": "early_meeting", "calendar_id": "synthetic"}
    wrong_chat = action("starter_activate", chat="elsewhere", **choice)
    assert wrong_chat.returncode == 0, wrong_chat.stderr
    assert "Open the starter suggestions in this chat" in json.loads(wrong_chat.stdout)["reply"]
    no_choice = action("starter_activate")
    assert no_choice.returncode == 0, no_choice.stderr
    assert "Choose the early-meeting check" in json.loads(no_choice.stdout)["reply"]
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before

    activated = action("starter_activate", **choice)
    assert activated.returncode == 0, activated.stderr
    assert json.loads(activated.stdout)["outcome"] == "changed"
    snapshot = tmp_path / "mac-checks.json"
    [card] = json.loads(snapshot.read_text())["checks"]
    assert (card["chat"], card["state"]) == ("origin", "on")

    paused = action("pause")
    assert paused.returncode == 0, paused.stderr
    [card] = json.loads(snapshot.read_text())["checks"]
    assert (card["chat"], card["state"], card["can_resume"]) == ("origin", "paused", True)
    # A subsequent invocation reloads the paused check and must leave it paused.
    repeated = action("starter_activate", **choice)
    assert repeated.returncode == 0, repeated.stderr
    assert json.loads(repeated.stdout)["outcome"] == "unchanged"
    assert json.loads(snapshot.read_text())["checks"] == [card]
