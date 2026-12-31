"""HEA-790 delivers a real scheduler snapshot through native chat refresh."""

import subprocess
import sys

import pytest
import yaml

from test_hea506_mac_workspace import ROOT, requires_swift, workspace_host


@requires_swift
@pytest.mark.timeout(255)  # The workspace fixture compiles the native harness.
def test_confirmed_weekday_reminder_posts_once_in_originating_chat(workspace_host, tmp_path, monkeypatch):
    _, binary, guards = workspace_host
    for source in ("hearth-nb", "hearth-nb-dev"):
        monkeypatch.syspath_prepend(str(ROOT / source / "src"))
    from hearth_nb_dev.eval.mac_checks_fixture import replay_weekday_reminder

    case = yaml.safe_load((ROOT / "evals/features/hea790-mac-reminder-lifecycle.yaml").read_text())["cases"][0]
    support = tmp_path / "profile"
    data = support / "data"
    data.mkdir(parents=True)
    for key in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    snapshot, due = replay_weekday_reminder(data, case["metadata"]["mac_weekday_reminder"])
    source = tmp_path / "first-due-snapshot.json"
    source.write_bytes(snapshot)

    run = subprocess.run([
        str(binary), "weekday-reminder", str(support), str(guards), sys.executable,
        str(source), due["id"], due["text"],
    ], capture_output=True, text=True, timeout=30, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
    })
    assert run.returncode == 0, run.stderr
