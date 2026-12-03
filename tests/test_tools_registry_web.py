"""Web tools must return TOOL_ERROR strings, not raise into the agent loop."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic_ai.models.test import TestModel

from hearth_daemon.agent import AgentDeps, build_agent
from hearth_daemon.approvals import ApprovalGate, register_default_executors
from hearth_daemon.config import Settings
from hearth_daemon.memory import MemoryStore
from hearth_daemon.skills.registry import SkillRegistry
from hearth_daemon.tools.web_research import WebResearchError


@pytest.mark.asyncio
async def test_search_web_returns_tool_error_when_backend_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hearth_daemon.tools.web_search as web_search_mod

    async def boom(*_a: object, **_k: object) -> list[str]:
        raise WebResearchError("Web search failed after 4 attempts (last HTTP 202).")

    monkeypatch.setattr(web_search_mod, "search_web_urls", boom)

    settings = Settings(data_dir=tmp_path / "cfg")
    agent = build_agent(settings)
    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    skills = SkillRegistry(memory, tmp_path / "skills")
    deps = AgentDeps(
        memory=memory,
        approvals=approvals,
        skills=skills,
        chat_id="1",
        user_turn_text="Use the web to find Pride and Prejudice author.",
        tool_profile="all",
        tools_invoked=[],
    )
    test_model = TestModel(call_tools=["search_web"], custom_output_text="No results.")
    result = await agent.run(
        "Use the web to find Pride and Prejudice author.",
        deps=deps,
        model=test_model,
    )
    assert "search_web" in deps.tools_invoked
    assert deps.research_tool_error is True
    assert isinstance(result.output, str)
    memory.close()


@pytest.mark.asyncio
async def test_search_web_tool_uses_module_level_search_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hearth_daemon.tools.web_search as web_search_mod

    seen: list[str] = []

    async def stub(query: str, *, max_results: int = 5, client=None) -> list[str]:
        seen.append(query)
        return ["https://hearth-eval-search.example/stub"]

    monkeypatch.setattr(web_search_mod, "search_web_urls", stub)

    settings = Settings(data_dir=tmp_path / "cfg")
    agent = build_agent(settings)
    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    skills = SkillRegistry(memory, tmp_path / "skills")
    deps = AgentDeps(
        memory=memory,
        approvals=approvals,
        skills=skills,
        chat_id="1",
        user_turn_text="Use the web to find official Python site.",
        tool_profile="all",
        tools_invoked=[],
    )
    test_model = TestModel(call_tools=["search_web"], custom_output_text="Done.")
    await agent.run(
        "Use the web to find official Python site.",
        deps=deps,
        model=test_model,
    )
    assert seen
    memory.close()


@pytest.mark.asyncio
async def test_research_fetch_search_fallback_swallows_search_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hearth_daemon.tools.research_fetch as research_fetch_mod

    async def boom(*_a: object, **_k: object) -> list[str]:
        raise WebResearchError("Web search failed after 4 attempts (last HTTP 202).")

    async def fake_fetch(url: str, *, max_bytes: int = 512_000, client=None, timeout=15.0) -> str:
        _ = url
        return "fixture page"

    import hearth_daemon.tools.web_search as web_search_mod
    import hearth_daemon.tools.web_research as web_research_mod

    monkeypatch.setattr(web_search_mod, "search_web_urls", boom)
    monkeypatch.setattr(web_research_mod, "fetch_page_text", fake_fetch)

    _url, body, _allowed = await research_fetch_mod.fetch_research_page_with_fallback(
        "https://invented.example/only-from-search",
        user_text="look up Paris weather on the web",
        allowed_urls=set(),
        max_bytes=50_000,
    )
    assert body.startswith("TOOL_ERROR")
    assert "not allowed" in body.lower() or "could not" in body.lower()