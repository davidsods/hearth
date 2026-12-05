"""Hermetic eval harness smoke for hearth_nb (HEA-158 part 1)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from hearth_nb.eval._repo_root import find_repo_root
from hearth_nb.eval.loader import load_dataset


REPO = find_repo_root()


def test_regression_case_datasets_load() -> None:
    web = load_dataset(REPO / "evals" / "reliability-web-search.yaml")
    names = {c.name for c in web.cases if c.name}
    assert "rel-web-sf-abbrev-right-city" in names
    assert "hea72_long_page_truncated" in names


def test_missing_baseline_errors_clearly(tmp_path: Path) -> None:
    env = os.environ.copy()
    root_src = str(REPO / "src")
    hearth_nb_src = str(REPO / "hearth-nb" / "src")
    env["PYTHONPATH"] = f"{hearth_nb_src}:{root_src}"
    env.setdefault("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    missing = tmp_path / "no-such-baseline.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_nb.eval",
            "--dataset",
            str(REPO / "evals" / "reliability-tools.yaml"),
            "--mock",
            "--repeat",
            "5",
            "--seed",
            "42",
            "--gate",
            "--baseline",
            str(missing),
        ],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = (proc.stderr or "") + (proc.stdout or "")
    assert "baseline file missing" in combined or "BASELINE_MISSING" in combined
    assert proc.returncode != 0


@pytest.mark.asyncio
async def test_v2_mock_gate_smoke() -> None:
    env = os.environ.copy()
    root_src = str(REPO / "src")
    hearth_nb_src = str(REPO / "hearth-nb" / "src")
    env["PYTHONPATH"] = f"{hearth_nb_src}:{root_src}"
    env.setdefault("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_nb.eval",
            "--v2",
            "--mock",
            "--repeat",
            "5",
            "--seed",
            "42",
            "--gate",
        ],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert "GATE_FAIL" not in (proc.stderr or ""), proc.stderr
    assert proc.returncode in (0, 1), proc.stderr or proc.stdout