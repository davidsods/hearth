"""Old daemon Ollama body for the same web prompt (HEA-166 comparison)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_daemon.agent import build_agent
from hearth_daemon.approvals import ApprovalGate, register_default_executors
from hearth_daemon.config import Settings
from hearth_daemon.memory import MemoryStore
from hearth_daemon.session import ConversationService
from hearth_daemon.skills.registry import SkillRegistry
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer


def _tool_names(body: dict) -> list[str]:
    found: list[str] = []
    for tool in body.get("tools") or []:
        fn = tool.get("function") if isinstance(tool, dict) else None
        if isinstance(fn, dict) and isinstance(fn.get("name"), str):
            found.append(fn["name"])
        elif isinstance(tool, dict) and isinstance(tool.get("name"), str):
            found.append(tool["name"])
    return found


def test_daemon_web_turn_sends_search_and_research(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _search(*_args: object, **_kwargs: object) -> str:
        return "https://example.com — hermetic result"

    monkeypatch.setattr("hearth_daemon.session.run_web_search", _search)
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "Paris is rainy."}]))
    server.start()
    try:
        settings = Settings(
            data_dir=tmp_path / "data",
            ollama_base_url=server.base_url,
            ollama_model="llama3.2",
            intent_router_mode="deterministic",
        )
        memory = MemoryStore(tmp_path / "hearth.db")
        approvals = ApprovalGate(memory)
        register_default_executors(approvals)
        service = ConversationService(
            memory=memory,
            approvals=approvals,
            skills=SkillRegistry(memory, tmp_path / "skills"),
            agent=build_agent(settings),
            settings=settings,
        )

        async def _turn() -> None:
            await service.handle_turn("c1", "Search the web for Paris weather")

        asyncio.run(_turn())
        assert server.state.chat_requests, "daemon should POST /v1/chat/completions"
        names = _tool_names(server.state.chat_requests[0])
        assert "search_web" in names
        assert "research_web_page" in names
        assert "cancel_reminder" not in names
        assert "send_outbound_message" not in names
        memory.close()
    finally:
        server.stop()
