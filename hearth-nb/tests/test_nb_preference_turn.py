"""HEA-173: deterministic remember-preference save in hearth-nb runtime."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.app import HearthSettings, chat
from hearth_nb.memory_store import (
    PreferenceMemoryStore,
    bind_turn_preference_memory,
    reset_turn_preference_memory,
    preference_memory_store,
)
from hearth_nb.preference_reply import incomplete_preference_reply
from hearth_nb.preference_turn import prepare_preference_turn
from hearth_nb.tools.pool import build_hearth_tool_pool
from hearth_nb.tools.registry import build_routed_tool_registry
from hearth_nb.intent_router import resolve_turn_route
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer


def _settings(tmp_path: Path, base_url: str) -> HearthSettings:
    return HearthSettings(
        ollama_base_url=base_url,
        ollama_model="llama3.2",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path / "data",
    )


def _gate(tmp_path: Path) -> ApprovalGate:
    db = tmp_path / "approvals.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    return ApprovalGate(PendingApprovalStore(db))


def _registry(user_text: str, tmp_path: Path, settings: HearthSettings):
    route = asyncio.run(resolve_turn_route(user_text, settings))
    return build_routed_tool_registry(
        build_hearth_tool_pool(settings),
        user_text=user_text,
        route=route,
        gate=_gate(tmp_path),
        chat_id="test",
    )


@pytest.mark.parametrize(
    "prompt,key,value",
    [
        ("Remember that my favorite color is green", "favorite_color", "green"),
    ],
)
def test_pattern_save_persists_and_asks_deterministically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prompt: str, key: str, value: str
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "hearth.db"))
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    store = PreferenceMemoryStore(tmp_path / "hearth.db")
    registry = _registry(prompt, tmp_path, settings)

    token = bind_turn_preference_memory(store)
    try:
        out = asyncio.run(
            prepare_preference_turn(
                prompt, settings=settings, registry=registry, memory=store
            )
        )
    finally:
        reset_turn_preference_memory(token)
    assert out is not None
    assert out.reply is not None
    assert "Saved your preference" in out.reply
    assert out.tools_invoked == ["save_preference"]
    assert store.get_preference(key) is not None
    assert store.get_preference(key).value == value


def test_incomplete_preference_asks_without_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "hearth.db"))
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    store = PreferenceMemoryStore(tmp_path / "hearth.db")
    prompt = "Remember my preference: favorite_color is"

    out = asyncio.run(
        prepare_preference_turn(prompt, settings=settings, registry=None, memory=store)
    )
    assert out is not None
    assert out.reply == incomplete_preference_reply()
    assert out.tools_invoked == []
    assert store.get_preference("favorite_color") is None


def test_chat_short_circuits_without_ollama_on_remember_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "hearth.db"))
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "should not run"}]))
    v1_url, _native = server.start()
    try:
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", v1_url)
        reply = asyncio.run(
            chat(
                "Remember that my favorite color is green",
                settings=_settings(tmp_path, v1_url),
                approval_gate=_gate(tmp_path),
            )
        )
        assert "Saved your preference" in reply
        assert len(server.state.chat_requests) == 0
        store = preference_memory_store(_settings(tmp_path, v1_url))
        assert store.get_preference("favorite_color") is not None
    finally:
        server.stop()