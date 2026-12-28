"""Re-run only the two existing nodes in the order that leaked the Mail turn."""

import os
from pathlib import Path
import subprocess
import sys

import yaml


def test_mail_then_reminder_confirmation(tmp_path):
    root = Path(__file__).resolve().parents[1]
    dataset = root.parent / "evals/features/hea582-pytest-order-isolation.yaml"
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    assert case["name"] == "ordered-pair-reproduced-or-environment-named"
    nodes = [
        "tests/test_hea305_mail_safety_fixture.py::test_injection_list_wraps_untrusted",
        "tests/test_hea179_reminder_actions.py::test_cancel_prompt_then_yes_cancels_once",
    ]
    assert case["metadata"]["pytest_order"] == nodes
    # Keep the interpreter and its imports, but do not inherit other tests'
    # app settings, local paths or account environment.
    env = {k: os.environ[k] for k in ("PATH", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE") if k in os.environ}
    env.update(HOME=str(tmp_path), TMPDIR=str(tmp_path), HEARTH_DATA_DIR=str(tmp_path / "data"))
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rA", "--tb=short", *nodes],
        cwd=root,
        env=env,
        capture_output=True, text=True, timeout=90,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    for node in nodes:
        assert f"PASSED {node}" in run.stdout, run.stdout
