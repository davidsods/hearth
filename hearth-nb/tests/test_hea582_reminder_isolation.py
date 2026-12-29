"""Re-run the Mail and reminder nodes in the order that leaked the Mail turn.

On pinned main (6a757ba04ff1abcfc54b9deef855a4c6da3d0b10), the original
isolated run in commit 1b4aaf67 recorded 1 passed and 1 failed in 2.20 s.
With the test-only cleanup it recorded 2 passed in 1.64 s.

The review rerun used macOS arm64, the .venv-ci-pytest interpreter
(Python 3.14.3, pytest 8.4.2, nanobot-ai 0.4.2), and a fresh temporary HOME.
The sandbox blocked the fake server, so both runs used an inert Ollama URL
in a temporary copy. With the order below, the reminder stayed pending
before cleanup (1 passed, 1 failed in 2.38 s). After adding the cleanup,
both passed in 1.70 s. The wrapper failed in 3.47 s and then passed in 2.75 s.
The original 65-failure selection and its link to this pair remain open.
"""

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
        [sys.executable, "-m", "pytest", "-v", "--color=no", "--tb=short", *nodes],
        cwd=root,
        env=env,
        capture_output=True, text=True, timeout=90,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    passed = [
        line.split()[0]
        for line in run.stdout.splitlines()
        if line.startswith("tests/") and line.split()[1:2] == ["PASSED"]
    ]
    assert passed == nodes, run.stdout
