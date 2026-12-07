"""HEA-107: new rewrite eval dataset is schema-valid."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def test_reliability_rewrite_yaml_schema() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{REPO / 'hearth-nb' / 'src'}:{REPO / 'src'}" + (
        f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else ""
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_nb.eval",
            "--check-schema",
            "--dataset",
            str(REPO / "evals" / "reliability-rewrite.yaml"),
        ],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "schema OK" in (proc.stdout or "")