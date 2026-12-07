"""HEA-144: reliability-everyday runs on nb engine when the flag is enabled."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

REPO = Path(__file__).resolve().parents[2]

_SKIP_NO_EVAL_DEPS = (
    "hearth_nb.eval delegates to hearth_daemon.eval; install pydantic-ai "
    "(hearth-daemon dev venv or CI eval venv), not the hash-pinned nb-only venv"
)


def _eval_harness_deps_available() -> bool:
    try:
        import pydantic_ai  # noqa: F401
    except ImportError:
        return False
    try:
        import nanobot  # noqa: F401
    except ImportError:
        return False
    return True


def _env(*, ollama_base_url: str) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{REPO / 'hearth-nb' / 'src'}:{REPO / 'src'}" + (
        f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else ""
    )
    env["HEARTH_NB_EVERYDAY_ENABLED"] = "1"
    env["HEARTH_OLLAMA_BASE_URL"] = ollama_base_url
    return env


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "should not run"}]))
    server.start()
    try:
        yield server
    finally:
        server.stop()


def test_everyday_case_nb_engine_not_gap(fake_ollama: FakeOllamaServer) -> None:
    if not _eval_harness_deps_available():
        pytest.skip(_SKIP_NO_EVAL_DEPS)

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_nb.eval",
            "--dataset",
            str(REPO / "evals" / "reliability-everyday.yaml"),
            "--case",
            "hea79-arithmetic",
            "--repeat",
            "1",
            "--engine",
            "nb",
        ],
        cwd=REPO,
        env=_env(ollama_base_url=fake_ollama.base_url),
        capture_output=True,
        text=True,
        check=False,
    )
    combined = (proc.stdout or "") + (proc.stderr or "")
    assert proc.returncode == 0, combined
    assert "GAP\thea79-arithmetic" not in combined, combined
    assert "UNSUPPORTED:" not in combined, combined
    assert "PASS\thea79-arithmetic" in combined, combined