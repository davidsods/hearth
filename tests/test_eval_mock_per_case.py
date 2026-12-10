"""Per-case TestModel overrides for hermetic eval (HEA-67)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic_ai.models.test import TestModel

from hearth_daemon.eval.runner import (
    _current_mock_call_tools,
    _current_mock_reply,
    _effective_test_model,
)


def test_effective_test_model_merges_per_case_overrides() -> None:
    base = TestModel(
        call_tools=["search_web"],
        custom_output_text="base reply",
        seed=42,
    )
    _current_mock_call_tools.set(("research_web_page",))
    _current_mock_reply.set("override reply")
    try:
        model = _effective_test_model(base)
        assert model is not None
        assert list(model.call_tools) == ["research_web_page"]
        assert model.custom_output_text == "override reply"
    finally:
        _current_mock_call_tools.set(None)
        _current_mock_reply.set(None)

    assert _effective_test_model(base) is base


@pytest.mark.asyncio
async def test_telegram_tools_gate_mock_smoke() -> None:
    import os
    import subprocess
    import sys

    repo = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo / "src") + (
        f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else ""
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_daemon.eval",
            "--dataset",
            "evals/reliability-telegram-tools.yaml",
            "--mock",
            "--repeat",
            "5",
            "--seed",
            "42",
            "--gate",
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert "GATE_FAIL" not in (proc.stderr or ""), proc.stderr
    assert proc.returncode == 0, proc.stderr or proc.stdout


@pytest.mark.asyncio
async def test_hea179_reminder_actions_gate_mock_smoke() -> None:
    import os
    import subprocess
    import sys

    repo = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo / "src") + (
        f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else ""
    )
    env["HEARTH_NB_REMINDERS_ENABLED"] = "1"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_daemon.eval",
            "--dataset",
            "evals/features/hea179-reminder-actions.yaml",
            "--engine",
            "nb",
            "--mock",
            "--repeat",
            "5",
            "--seed",
            "42",
            "--gate",
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert "GATE_FAIL" not in (proc.stderr or ""), proc.stderr
    assert proc.returncode == 0, proc.stderr or proc.stdout


@pytest.mark.asyncio
async def test_telegram_documents_gate_mock_smoke() -> None:
    import os
    import subprocess
    import sys

    repo = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo / "src") + (
        f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else ""
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_daemon.eval",
            "--dataset",
            "evals/reliability-telegram-documents.yaml",
            "--mock",
            "--repeat",
            "5",
            "--seed",
            "42",
            "--gate",
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert "GATE_FAIL" not in (proc.stderr or ""), proc.stderr
    assert proc.returncode == 0, proc.stderr or proc.stdout