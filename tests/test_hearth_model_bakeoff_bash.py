"""Bash smoke tests for hearth-model-bakeoff.sh."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "hearth-model-bakeoff.sh"


def test_bakeoff_script_bash_n() -> None:
    proc = subprocess.run(
        ["bash", "-n", str(SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_bakeoff_dry_run() -> None:
    proc = subprocess.run(
        ["bash", str(SCRIPT), "--models", "llama3.2", "--dry-run"],
        cwd=REPO_ROOT,
        env={**os.environ, "HEARTH_PYTHON": sys.executable},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "tool-call-accuracy" in proc.stdout