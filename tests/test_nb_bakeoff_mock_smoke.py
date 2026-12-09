"""Short nb-engine mock bake-off orchestration (no Ollama)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_nb_bakeoff_mock_single_model(tmp_path: Path) -> None:
    out = tmp_path / "bakeoff-out"
    env = {
        **os.environ,
        "PYTHONPATH": ":".join(
            [
                str(REPO / "src"),
                str(REPO / "hearth-nb" / "src"),
                str(REPO / "hearth-nb-dev" / "src"),
            ]
        ),
        "HEARTH_NB_MODEL_BAKEOFF_ENABLED": "1",
        "HEARTH_INTENT_ROUTER": "deterministic",
    }
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_nb.eval.bakeoff",
            "--models",
            "llama3.2",
            "--mock",
            "--repeat",
            "1",
            "--output-dir",
            str(out),
        ],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-6000:] if proc.stderr else proc.stdout[-6000:]
    payload = (out / "summary.json").read_text(encoding="utf-8")
    assert '"engine": "nb"' in payload