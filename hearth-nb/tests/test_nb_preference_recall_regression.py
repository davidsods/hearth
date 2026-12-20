"""HEA-177: CI regression for the Mac two-turn preference recall path.

Fails on main (prefs not injected / no deterministic recall): turn 2 only sees
``(none yet)`` in the system prompt and the stub model says it does not know.
Passes with the recall fix: teal is returned without relying on model memory.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.app import HearthSettings, chat
from hearth_nb.document_memory import hearth_db_store

from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

TURN1 = "my favorite color is teal"
TURN2 = "What is my favorite color?"
STUB_RECALL_DENY = "I don't know your favorite color."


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


def _system_prompt_from_request(request: dict) -> str:
    for message in request.get("messages") or []:
        if message.get("role") == "system":
            content = message.get("content")
            if isinstance(content, str):
                return content
    return ""


@pytest.fixture
def preference_turn_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")


def test_mac_two_turn_recall_surfaces_saved_teal_in_pipeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preference_turn_on: None,
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "hearth.db"))
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(
        ChatScript(
            replies=[
                {"content": "ignored by preference finalize"},
                {"content": STUB_RECALL_DENY},
            ]
        )
    )
    v1_url, _native = server.start()
    settings = _settings(tmp_path, v1_url)
    gate = _gate(tmp_path)
    try:
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", v1_url)
        save_reply = asyncio.run(chat(TURN1, settings=settings, approval_gate=gate))
        store = hearth_db_store(tmp_path / "data")
        fact = store.get_preference("favorite_color")
        assert fact is not None and fact.value == "teal"
        assert "Saved your preference" in save_reply

        recall_reply = asyncio.run(chat(TURN2, settings=settings, approval_gate=gate))
        assert "teal" in recall_reply.lower()
        assert STUB_RECALL_DENY not in recall_reply

        if len(server.state.chat_requests) >= 2:
            system = _system_prompt_from_request(server.state.chat_requests[1])
            assert "teal" in system or "favorite_color: teal" in system
        else:
            assert len(server.state.chat_requests) == 1
    finally:
        server.stop()

@pytest.mark.parametrize("phrase", ["remember that I like oolong tea", "I like oolong tea"])
def test_tea_preference_saves_and_recalls_without_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preference_turn_on: None, phrase: str,
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "data" / "nb" / "hearth.db"))
    server = FakeOllamaServer(model_name="llama3.2")
    url, _ = server.start()
    try:
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", url)
        settings = _settings(tmp_path, url)
        gate = _gate(tmp_path)
        saved = asyncio.run(chat(phrase, settings=settings, approval_gate=gate))
        assert saved == "Saved your preference: tea preference is oolong tea."
        fact = hearth_db_store(tmp_path / "data").get_preference("tea_preference")
        assert fact is not None and fact.value == "oolong tea"
        recalled = asyncio.run(chat("What is my tea preference?", settings=settings, approval_gate=gate))
        assert recalled == "Your tea preference is oolong tea."
        assert not server.state.chat_requests
    finally:
        server.stop()
