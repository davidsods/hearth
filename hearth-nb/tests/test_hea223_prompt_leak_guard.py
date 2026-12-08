"""HEA-223: block llama3.2 system-prompt dumps in assistant replies and thread replay."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.app import chat
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.reply_prompt_guard import SAFE_SYSTEM_PROMPT_LEAK_REPLY
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer
from hearth_nb.reply_prompt_guard import (
    SAFE_SYSTEM_PROMPT_LEAK_REPLY,
    block_system_prompt_leak_reply,
    reply_looks_like_system_prompt_leak,
)
from hearth_nb.thread_history import replay_stored_assistant, replay_text_messages


def _sample_leak() -> str:
    return (
        "Here is the updated file:\n\n"
        "## Layer 1 — Who you are\n\n"
        "You are Hearth, a private personal assistant running only on this Mac. "
        "All model inference runs locally through Ollama on this machine — never in the cloud.\n\n"
        "## Layer 2 — What you can do now\n\n"
        "Only tools listed in the Working tools block below exist for you this turn."
    )


def test_guard_detects_layer_dump() -> None:
    assert reply_looks_like_system_prompt_leak(_sample_leak())


def test_guard_blocks_layer_dump() -> None:
    out = block_system_prompt_leak_reply(_sample_leak())
    assert out == SAFE_SYSTEM_PROMPT_LEAK_REPLY
    assert "## Layer 1" not in out


def test_guard_allows_short_normal_reply() -> None:
    normal = "Notes aren't enabled here, so I can't save that yet."
    assert not reply_looks_like_system_prompt_leak(normal)
    assert block_system_prompt_leak_reply(normal) == normal


def test_guard_allows_short_layer_quote_without_dump() -> None:
    quote = 'Someone once joked about "## Layer 1 — Who you are" in a blog post.'
    assert not reply_looks_like_system_prompt_leak(quote)
    assert block_system_prompt_leak_reply(quote) == quote


def test_finalize_turn_reply_applies_guard() -> None:
    out = finalize_turn_reply(
        "Add a note that the kettle is in the cupboard.",
        _sample_leak(),
        tool_results=[],
    )
    assert out == SAFE_SYSTEM_PROMPT_LEAK_REPLY


def test_replay_drops_leaked_assistant_turn() -> None:
    assert replay_stored_assistant(_sample_leak()) == []
    pairs = [
        ("user", "Add a note that the kettle is in the cupboard."),
        ("assistant", _sample_leak()),
    ]
    replayed = replay_text_messages(pairs)
    assert replayed == [{"role": "user", "content": pairs[0][1]}]


def test_replay_keeps_clean_assistant_turn() -> None:
    clean = "I can't save notes on this setup yet."
    assert replay_stored_assistant(clean) == [{"role": "assistant", "content": clean}]


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": _sample_leak()}]))
    server.start()
    try:
        yield server
    finally:
        server.stop()


def test_chat_turn_blocks_model_prompt_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ollama: FakeOllamaServer
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", fake_ollama.base_url)
    monkeypatch.delenv("HEARTH_NB_NOTES_ENABLED", raising=False)
    prompt = "Add a note that the kettle is in the cupboard."
    reply = asyncio.run(chat(prompt))
    assert reply == SAFE_SYSTEM_PROMPT_LEAK_REPLY
    assert "## Layer 1" not in reply