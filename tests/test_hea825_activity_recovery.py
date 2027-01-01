"""Drive Activity's recovery actions with isolated synthetic journals."""

import json
import shutil
import sqlite3
import subprocess

import pytest
import yaml

from test_hea506_mac_workspace import ROOT, requires_swift, workspace_guards, workspace_host


@requires_swift
@pytest.mark.timeout(290)  # Includes compiling the native workspace driver with a cold Swift cache.
def test_activity_explains_journal_failures_and_offers_recovery(workspace_host, tmp_path):
    _, binary, _ = workspace_host
    executable = shutil.copy2(binary, tmp_path / "workspace-check")
    case = yaml.safe_load(
        (ROOT / "evals/features/hea825-activity-unavailable-reason.yaml").read_text()
    )["cases"][0]
    assert case["name"].startswith("hea825-")
    fixture = case["metadata"]
    env = {"HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path),
           "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    for state in fixture["scenarios"]:
        support = tmp_path / state["name"]
        journal = support / "data/nb/hearth.db"
        journal.parent.mkdir(parents=True)
        scenario = {"spoken": state["spoken"], "hidden": fixture["hidden"],
                    "settings": state.get("settings"), "checkHeading": True}
        if "afterRetry" in state:
            # SQLite can open the file but cannot read the journal table.
            journal.write_text(" ".join(fixture["hidden"]))
            repaired = support / "repaired.db"
            with sqlite3.connect(repaired) as db:
                db.execute("""CREATE TABLE action_journal (
                    id TEXT PRIMARY KEY, created_at TEXT, action_type TEXT,
                    forward_json TEXT, inverse_json TEXT
                )""")
                row = fixture["row"]
                db.execute("INSERT INTO action_journal VALUES (?, ?, ?, ?, ?)",
                           ("synthetic", row["at"], row["action"], json.dumps(row["forward"]), "{}"))
            db.close()
            scenario.update(repairPath=str(repaired), afterRetry=state["afterRetry"])
        before = repaired.read_bytes() if "afterRetry" in state else None
        scenario_path = support / "activity.json"
        scenario_path.write_text(json.dumps(scenario))
        subprocess.run([str(executable), "activity", str(support), str(scenario_path),
                        "-AppleLocale", "en_US", "-hearthNbCutoverEnabled", "YES",
                        "-hearthEngine", state["engine"], "-hearth.firstLaunch.enabled", "YES",
                        "-hearth.onboarding.completed", "NO"], env=env, check=True, timeout=30)
        if before is None:
            assert not journal.exists()
        else:
            assert journal.read_bytes() == before
