"""HEA-138 part 2: hearth-nb system_v1 prompt on the Ollama wire (hermetic fake)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.app import chat
from hearth_nb.prompts.loader import PROMPT_VERSION, load_system_prompt_template
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

# Nanobot ContextBuilder identity / memory / tool contract (must not appear on the wire).
_NANOBOT_LEAK_MARKERS = (
    "Tool Usage Notes",
    "Nanobot's agent workspace",
    "# Long-term Memory",
    "memory/MEMORY.md",
    "agent/tool_contract",
)


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "ok"}]))
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_INSTALL_RAM_GB", "48")
    monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)


def _system_text(body: dict) -> str:
    messages = body.get("messages") or []
    system_parts = [
        str(m.get("content", ""))
        for m in messages
        if m.get("role") == "system"
    ]
    assert system_parts, "expected exactly one system message from hearth prompt loader"
    return "\n".join(system_parts)


def test_chat_request_uses_system_v1_not_nanobot_templates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    _env(monkeypatch, tmp_path, fake_ollama.base_url)
    template = load_system_prompt_template()
    asyncio.run(chat("Say hi"))
    body = fake_ollama.state.chat_requests[-1]
    system = _system_text(body)
    assert PROMPT_VERSION in template
    assert "You are Hearth, a private personal assistant" in system
    assert "Runtime (authoritative):" in system
    assert "Working tools (only these may be offered when needed):" in system
    for marker in _NANOBOT_LEAK_MARKERS:
        assert marker not in system
    assert "tools" not in body


def test_tool_profile_none_lists_no_working_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    _env(monkeypatch, tmp_path, fake_ollama.base_url)
    asyncio.run(chat("What is 2+2?"))
    body = fake_ollama.state.chat_requests[-1]
    system = _system_text(body)
    assert "(none this turn)" in system
    assert "tools" not in body