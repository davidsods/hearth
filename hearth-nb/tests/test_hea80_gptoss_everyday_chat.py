"""HEA-80: gpt-oss everyday chat eval case (mock replay + model override)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
_DATASET = REPO / "evals/features/hea80-gptoss-everyday-chat.yaml"
_CASES = yaml.safe_load(_DATASET.read_text(encoding="utf-8"))["cases"]


def _env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = (
        f"{REPO / 'hearth-nb-dev' / 'src'}:{REPO / 'hearth-nb' / 'src'}:{REPO / 'src'}"
        + (f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else "")
    )
    env.setdefault("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    env.setdefault("HEARTH_INTENT_ROUTER", "deterministic")
    return env


@pytest.fixture(scope="module")
def eval_deps() -> None:
    pytest.importorskip("pydantic_evals")


def test_hea80_dataset_schema(eval_deps: None) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_nb.eval",
            "--check-schema",
            "--dataset",
            str(_DATASET),
        ],
        cwd=REPO,
        env=_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "schema OK" in (proc.stdout or "")


def test_hea80_mock_eval_passes_repeat_five(eval_deps: None) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_nb.eval",
            "--engine",
            "nb",
            "--mock",
            "--dataset",
            str(_DATASET),
            "--repeat",
            "5",
            "--seed",
            "42",
        ],
        cwd=REPO,
        env=_env(),
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    combined = (proc.stdout or "") + (proc.stderr or "")
    assert proc.returncode == 0, combined[-8000:]
    assert "5/5 passed" in combined or "25/25 passed" in combined


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_mock_reply_matches_behavior_check(case: dict) -> None:
    from hearth_nb.finalize_reply import finalize_turn_reply
    from hearth_nb.reply_sanitize import sanitize_assistant_reply

    meta = case["metadata"]
    prompt = case["inputs"]["prompt"]
    raw = str(meta["mock_reply"])
    reply = finalize_turn_reply(prompt, raw, tool_results=[])
    behavior = next(
        ev.get("HearthBehaviorCheck") for ev in case["evaluators"] if "HearthBehaviorCheck" in ev
    )
    lower = reply.lower()
    for token in behavior.get("require_substrings") or []:
        assert token.lower() in lower
    for token in behavior.get("forbid_substrings") or []:
        assert token.lower() not in lower
    assert sanitize_assistant_reply(raw) == reply