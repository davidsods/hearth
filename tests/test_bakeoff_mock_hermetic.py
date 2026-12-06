"""Mock evals (bakeoff and eval CLI) must never reach Ollama or the web (HEA-204)."""

from __future__ import annotations

import collections
import socket
import subprocess
from pathlib import Path
from typing import Any

import pytest

import hearth_daemon.tools.web_research as web_research
import hearth_daemon.tools.web_search as web_search
from hearth_daemon.eval.__main__ import _async_main, _build_parser
from hearth_daemon.eval.bakeoff import run_bakeoff


@pytest.fixture
def outbound(monkeypatch: pytest.MonkeyPatch) -> collections.Counter[str]:
    """Refuse and count every outbound attempt, loopback (Ollama) included."""
    attempts: collections.Counter[str] = collections.Counter()

    def refuse(kind: str) -> Any:
        def _refuse(*args: Any, **_kwargs: Any) -> Any:
            # connect(self, address) vs getaddrinfo(host, port) / search(query, n)
            target = args[1] if kind == "connect" else args[0]
            attempts[f"{kind} {target}"] += 1
            raise OSError(f"{kind} blocked in hermetic test")

        return _refuse

    monkeypatch.setattr(socket.socket, "connect", refuse("connect"))
    monkeypatch.setattr(socket, "getaddrinfo", refuse("getaddrinfo"))
    # ddgs uses a native HTTP client that bypasses Python sockets.
    monkeypatch.setattr(web_search, "_ddgs_search_sync", refuse("ddgs"))

    real_run = subprocess.run

    def guarded_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, (list, tuple)) and Path(str(cmd[0])).name == "ollama":
            attempts[f"subprocess {' '.join(cmd)}"] += 1
            raise OSError("ollama CLI blocked in hermetic test")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", guarded_run)
    return attempts


async def test_bakeoff_mock_makes_no_outbound_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outbound: collections.Counter[str],
) -> None:
    # Even an explicit live-router setting must not defeat --mock.
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "hybrid")
    # run_bakeoff sets this itself; register it so monkeypatch restores it.
    monkeypatch.setenv("HEARTH_EVAL_HERMETIC_ONLY", "1")
    search, fetch = web_search.search_web_urls, web_research.fetch_page_text

    rc = await run_bakeoff(
        ["llama3.2"],
        repeat=1,
        seed=42,
        output_dir=tmp_path / "out",
        mock=True,
        baseline_model="llama3.2",
    )

    assert rc == 0
    assert (tmp_path / "out" / "summary.json").is_file()
    assert dict(outbound) == {}
    # The offline web stubs must not leak into later tests.
    assert web_search.search_web_urls is search
    assert web_research.fetch_page_text is fetch


async def test_eval_cli_mock_makes_no_outbound_calls(
    monkeypatch: pytest.MonkeyPatch, outbound: collections.Counter[str]
) -> None:
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    # No fixture covers this URL, so it used to fall through to live web search.
    args = _build_parser().parse_args(
        [
            "--mock",
            "--dataset",
            "evals/reliability-telegram-tools.yaml",
            "--case",
            "tg-web-dead-url-honest",
        ]
    )
    assert await _async_main(args) == 0
    assert dict(outbound) == {}
