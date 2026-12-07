"""HEA-246: plain-text help turns identify as Hearth and never reach the model."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.app import chat, load_settings
from hearth_nb.capabilities_help import build_capabilities_help_reply
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

_LEAKY_REPLY = "I am llama3.2, a Meta model served by Ollama."


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.mark.parametrize("user_text", ["What can you do?", "help"])
def test_help_turn_replies_as_hearth_without_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
    user_text: str,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": _LEAKY_REPLY}]))

    reply = asyncio.run(chat(user_text, settings=load_settings()))

    assert reply == build_capabilities_help_reply(web_research_enabled=True)
    assert reply.startswith("I'm Hearth")
    lower = reply.lower()
    for name in ("llama", "ollama", "gpt", "qwen", "nanobot", "openai", "meta "):
        assert name not in lower
    assert fake_ollama.state.chat_requests == []
