"""Short mock bake-off orchestration (no Ollama)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_bakeoff_mock_single_model(tmp_path: Path) -> None:
    out = tmp_path / "bakeoff-out"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_daemon.eval.bakeoff",
            "--models",
            "llama3.2",
            "--mock",
            "--repeat",
            "1",
            "--output-dir",
            str(out),
        ],
        cwd=REPO,
        env={**dict(**__import__("os").environ), "PYTHONPATH": str(REPO / "src")},
        capture_output=True,
        text=True,
        timeout=280,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-4000:] if proc.stderr else proc.stdout[-4000:]
    assert (out / "summary.json").is_file()
    assert (out / "summary.md").is_file()