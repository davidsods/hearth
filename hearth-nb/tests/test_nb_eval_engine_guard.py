"""HEA-196: nb eval must not silently run document (or mock) cases on the old engine."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def _env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{REPO / 'hearth-nb' / 'src'}:{REPO / 'src'}" + (
        f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else ""
    )
    return env


def test_document_case_nb_engine_is_gap_not_pass() -> None:
    """Would PASS on base main via old-engine fallback; must be GAP under --engine nb."""
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_nb.eval",
            "--dataset",
            str(REPO / "evals" / "reliability-telegram-documents.yaml"),
            "--mock",
            "--case",
            "hea73_short_pdf",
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
    assert proc.returncode == 1, combined
    assert "GAP\thea73_short_pdf" in combined
    assert "PASS\thea73_short_pdf" not in combined
    assert "hearth_daemon.documents" not in combined
    assert "UNSUPPORTED:" in combined


def test_nb_eval_engine_support_unit() -> None:
    from hearth_daemon.eval.runner import EvalRunConfig
    from hearth_nb.eval.engine_support import nb_engine_gap_reason

    class _Cfg:
        engine = "nb"
        test_model = object()
        mode = "full_agent"

    reason = nb_engine_gap_reason(
        case_inputs={"prompt": "hi"},
        case_metadata={"area": "routing"},
        config=_Cfg(),
    )
    assert reason is not None
    assert "TestModel" in reason