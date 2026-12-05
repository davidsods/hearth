"""Hermetic hearth-nb system prompt on fake Ollama (skipped unless hearth-nb is installed)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

pytest.importorskip("hearth_nb")

from hearth_nb.app import chat  # noqa: E402
from hearth_nb.prompts.loader import PROMPT_VERSION, load_system_prompt_template  # noqa: E402
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer  # noqa: E402

_NANOBOT_LEAK_MARKERS = (
    "Tool Usage Notes",
    "Nanobot's agent workspace",
    "# Long-term Memory",
)


def test_e2e_system_v1_on_wire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "ok"}]))
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
        monkeypatch.setenv("HEARTH_INSTALL_RAM_GB", "48")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
        asyncio.run(chat("Say hi"))
        body = server.state.chat_requests[0]
        system = "\n".join(
            m["content"] for m in body.get("messages", []) if m.get("role") == "system"
        )
        assert PROMPT_VERSION in load_system_prompt_template()
        assert "You are Hearth, a private personal assistant" in system
        for marker in _NANOBOT_LEAK_MARKERS:
            assert marker not in system
        assert "tools" not in body
    finally:
        server.stop()