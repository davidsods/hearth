"""Re-run only the two existing nodes in the order that leaked the Mail turn."""

import os
import subprocess
import sys
from pathlib import Path


def test_mail_then_reminder_confirmation(tmp_path):
    root = Path(__file__).resolve().parents[1]
    nodes = [
        "tests/test_hea305_mail_safety_fixture.py::test_injection_list_wraps_untrusted",
        "tests/test_hea179_reminder_actions.py::test_cancel_prompt_then_yes_cancels_once",
    ]
    # Keep OS startup settings and isolate the child from host configuration.
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT") if key in os.environ}
    env.update(
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        XDG_CONFIG_HOME=str(tmp_path / "config"),
        TMPDIR=str(tmp_path),
        TEMP=str(tmp_path),
        TMP=str(tmp_path),
        HEARTH_DATA_DIR=str(tmp_path / "data"),
    )
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rA", "--tb=short", *nodes],
        cwd=root,
        env=env,
        capture_output=True, text=True, timeout=90,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    for node in nodes:
        assert f"PASSED {node}" in run.stdout, run.stdout
