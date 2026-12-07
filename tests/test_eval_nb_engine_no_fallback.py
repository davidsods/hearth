"""HEA-196: ``--engine nb`` must not fall back to the old ConversationService path."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_daemon.config import Settings
from hearth_daemon.eval.document_fixtures import materialize_eval_document
from hearth_daemon.eval.runner import EvalRunConfig, EvalRuntime


@pytest.mark.asyncio
async def test_nb_engine_run_turn_with_document_refuses_old_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "0")
    settings = Settings(data_dir=tmp_path / "settings-placeholder")
    runtime = EvalRuntime(
        EvalRunConfig(settings=settings, work_dir=tmp_path / "work", engine="nb")
    )

    async def _boom(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("old engine handle_turn must not run under --engine nb")

    monkeypatch.setattr(runtime.service, "handle_turn", _boom)

    doc = materialize_eval_document(
        {"filename": "budget.pdf", "kind": "pdf", "text": "Budget is 42 dollars."},
        tmp_path / "doc",
    )
    try:
        out = await runtime.run_turn(
            "eval:hea196",
            "What is the budget?",
            inbound_document=doc,
        )
    finally:
        runtime.close()

    assert out.reply.startswith("(eval unsupported on nb engine:")
    assert out.tools_invoked == []


def test_nb_engine_cli_document_case_is_gap_not_old_engine_pass() -> None:
    """Integration: document harness run logs GAP, not hearth_daemon document ingest."""
    import os
    import subprocess
    import sys

    repo = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{repo / 'hearth-nb' / 'src'}:{repo / 'src'}" + (
        f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else ""
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_nb.eval",
            "--dataset",
            str(repo / "evals" / "reliability-telegram-documents.yaml"),
            "--mock",
            "--case",
            "hea73_short_pdf",
            "--repeat",
            "1",
            "--engine",
            "nb",
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = (proc.stdout or "") + (proc.stderr or "")
    assert proc.returncode == 1, combined
    assert "GAP\thea73_short_pdf" in combined
    assert "hearth_daemon.documents" not in combined