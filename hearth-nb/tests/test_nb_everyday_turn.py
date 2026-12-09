"""HEA-144: everyday pre-turn + traced marker on chat()."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hearth_nb.app import chat
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "should not run"}]))
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _boot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.setenv("HEARTH_NB_EVERYDAY_ENABLED", "1")


def test_everyday_short_circuits_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ollama: FakeOllamaServer
) -> None:
    _boot(monkeypatch, tmp_path, fake_ollama.base_url)
    reply = asyncio.run(chat("What is 17 * 23?"))
    assert "391" in reply
    assert fake_ollama.state.chat_requests == []


def test_number_only_math_is_traced_without_a_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb import tracing
    from hearth_nb.app import load_settings

    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_NB_EVERYDAY_ENABLED", "1")
    monkeypatch.setenv("HEARTH_TRACING", "1")
    provider = SimpleNamespace(aclose=AsyncMock())
    monkeypatch.setattr("hearth_nb.app._provider", lambda _config, _settings: provider)
    settings = load_settings()
    text = "What is 2+2? Reply with only the number."
    reply = asyncio.run(chat(text, settings=settings, trace_channel="telegram", tool_pool=[]))
    assert reply == "4"

    runtime = tracing.get_tracing(settings)
    assert runtime is not None
    [turn] = runtime.store.recent_turns(1)
    assert turn["user_message"] == text
    assert turn["final_reply"] == "4"
    assert turn["tools_invoked"] == ["everyday"]


def test_everyday_compute_maps_to_everyday_trace_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hearth_nb import tracing
    from hearth_nb.app import load_settings
    from hearth_nb.tracing_hook import TracingHook
    from nanobot.agent.tools.registry import ToolRegistry

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_NB_EVERYDAY_ENABLED", "1")
    settings = load_settings()
    runtime = tracing.get_tracing(settings)
    assert runtime is not None
    turn = tracing.TurnTrace(trace_id="t" * 32, runtime=runtime)
    hook = TracingHook(turn, model_name="llama3.2", num_ctx=4096, registry=ToolRegistry())
    hook.record_code_invoked_tool(
        "everyday_compute",
        arguments='{"query": "What is 17 * 23?"}',
        result="17 * 23 = 391",
    )
    assert hook.tools_invoked == ["everyday"]
