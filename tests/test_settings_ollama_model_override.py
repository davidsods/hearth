"""Settings must honor ollama_model from env and constructor keyword (HEA-80)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hearth_daemon.config import Settings

REPO = Path(__file__).resolve().parents[1]


def test_settings_ollama_model_keyword_override(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path, ollama_model="gpt-oss:20b")
    assert settings.ollama_model == "gpt-oss:20b"


def test_settings_ollama_model_env_var(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "gemma4:26b")
    settings = Settings(
        data_dir=tmp_path,
        _env_file=None,
    )
    assert settings.ollama_model == "gemma4:26b"


def test_settings_keyword_overrides_env_when_both_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "from-env")
    settings = Settings(data_dir=tmp_path, ollama_model="from-keyword", _env_file=None)
    assert settings.ollama_model == "from-keyword"


def test_bakeoff_mock_records_configured_model(tmp_path: Path) -> None:
    model = "bakeoff-test-model"
    out = tmp_path / "bakeoff-out"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_daemon.eval.bakeoff",
            "--models",
            model,
            "--mock",
            "--repeat",
            "1",
            "--output-dir",
            str(out),
        ],
        cwd=REPO,
        env={**dict(os.environ), "PYTHONPATH": str(REPO / "src")},
        capture_output=True,
        text=True,
        timeout=280,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-4000:] if proc.stderr else proc.stdout[-4000:]

    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    entry = next(m for m in summary["models"] if m["model"] == model)
    for suite_data in entry["suites"].values():
        assert suite_data["ollama_model"] == model

    case_dir = out / "cases" / model / "default"
    if case_dir.is_dir():
        sample = next(case_dir.glob("*.json"))
        case = json.loads(sample.read_text(encoding="utf-8"))
        assert case["model"] == model
        assert case["ollama_model_configured"] == model


def test_eval_run_summary_json_records_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import tempfile

    from hearth_daemon.eval.__main__ import _async_main, _build_parser

    eval_work = tmp_path / "hearth-eval-fixed"
    eval_work.mkdir()
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "eval-summary-model")
    monkeypatch.setattr(tempfile, "mkdtemp", lambda **_: str(eval_work))

    args = _build_parser().parse_args(["--mock", "--repeat", "1", "--case", "greeting"])
    rc = asyncio.run(_async_main(args))
    assert rc == 0
    summary = json.loads((eval_work / "run-summary.json").read_text(encoding="utf-8"))
    assert summary["ollama_model"] == "eval-summary-model"