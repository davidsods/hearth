"""HEA-144: reliability-everyday runs on nb engine when the flag is enabled."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


REPO = Path(__file__).resolve().parents[2]


def _env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{REPO / 'hearth-nb' / 'src'}:{REPO / 'src'}" + (
        f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else ""
    )
    env["HEARTH_NB_EVERYDAY_ENABLED"] = "1"
    return env


def test_everyday_case_nb_engine_not_gap() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_nb.eval",
            "--dataset",
            str(REPO / "evals" / "reliability-everyday.yaml"),
            "--mock",
            "--case",
            "hea79-arithmetic",
            "--repeat",
            "1",
            "--engine",
            "nb",
        ],
        cwd=REPO,
        env=_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    combined = (proc.stdout or "") + (proc.stderr or "")
    assert "GAP\thea79-arithmetic" not in combined, combined
    assert "UNSUPPORTED:" not in combined