"""PIP-54 / HEA-65: web-intent turns run a real search in code before the model answers."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic_ai.models.test import TestModel

from hearth_daemon.agent import AgentDeps, build_agent
from hearth_daemon.approvals import ApprovalGate, register_default_executors
from hearth_daemon.config import Settings
from hearth_daemon.memory import MemoryStore
from hearth_daemon.session import ConversationService
from hearth_daemon.skills.registry import SkillRegistry
from hearth_daemon.tools.web_research import WebResearchError
from hearth_daemon.tools.web_search_turn import run_web_search, validate_search_query


def _service(tmp_path: Path) -> tuple[ConversationService, MemoryStore]:
    settings = Settings(data_dir=tmp_path / "cfg", HEARTH_OLLAMA_MODEL="llama3.2")
    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    skills = SkillRegistry(memory, tmp_path / "skills")
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=skills,
        agent=build_agent(settings),
        settings=settings,
    )
    return service, memory


def _patch_web(monkeypatch: pytest.MonkeyPatch, calls: list[str], *, fail: bool = False) -> None:
    import hearth_daemon.tools.web_research as web_research_mod
    import hearth_daemon.tools.web_search as web_search_mod

    async def search(query: str, *, max_results: int = 5, client=None) -> list[str]:
        calls.append(query)
        if fail:
            raise WebResearchError("Web search failed after 2 attempts (last HTTP 202).")
        return ["https://scores.example/bears"]

    async def fetch(url: str, max_bytes: int = 0, **_: object) -> str:
        return "Menu\nFinal: Chicago Bears 27, Detroit Lions 24\nFooter"

    monkeypatch.setattr(web_search_mod, "search_web_urls", search)
    monkeypatch.setattr(web_research_mod, "fetch_page_text", fetch)


@pytest.mark.asyncio
async def test_implicit_web_turn_presearches_even_if_model_calls_no_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    _patch_web(monkeypatch, calls)
    service, memory = _service(tmp_path)
    model = TestModel(call_tools=[], custom_output_text="Bears won 27-24 (scores.example).")
    turn = await service.handle_turn("c1", "can you find the bears game score", model_override=model)
    assert calls == ["the bears game score"]
    assert "search_web" in turn.tools_invoked
    # Model saw the real results; history stores only the user's own text.
    rows = memory.get_recent_messages("c1", limit=5)
    assert rows[0].content == "can you find the bears game score"
    memory.close()


@pytest.mark.asyncio
async def test_model_search_call_after_presearch_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    _patch_web(monkeypatch, calls)
    service, memory = _service(tmp_path)
    model = TestModel(call_tools=["search_web"], custom_output_text="Done.")
    await service.handle_turn("c1", "Search the web for the bears game score", model_override=model)
    # TestModel passes its own arg for query; presearch ran once for the user query.
    assert calls.count("the bears game score") == 1
    memory.close()


@pytest.mark.asyncio
async def test_presearch_failure_gives_graceful_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    _patch_web(monkeypatch, calls, fail=True)
    service, memory = _service(tmp_path)
    model = TestModel(call_tools=[], custom_output_text="The Bears won 31-10!")
    turn = await service.handle_turn("c1", "what is the latest news on the bears", model_override=model)
    assert calls
    assert "couldn't complete that web lookup" in turn.reply
    assert "31-10" not in turn.reply
    memory.close()


@pytest.mark.asyncio
async def test_non_web_turn_does_not_search(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _patch_web(monkeypatch, calls)
    service, memory = _service(tmp_path)
    model = TestModel(call_tools=[], custom_output_text="Paris.")
    await service.handle_turn("c1", "What is the capital of France?", model_override=model)
    assert calls == []
    memory.close()


def test_validate_search_query() -> None:
    assert validate_search_query("  bears   score ") == "bears score"
    assert validate_search_query("", fallback="fallback q") == "fallback q"
    assert len(validate_search_query("x" * 500)) == 200


@pytest.mark.asyncio
async def test_run_web_search_caches_same_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    _patch_web(monkeypatch, calls)
    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    deps = AgentDeps(
        memory=memory,
        approvals=approvals,
        skills=SkillRegistry(memory, tmp_path / "skills"),
        chat_id="1",
        user_turn_text="bears score",
        tools_invoked=[],
    )
    first = await run_web_search(deps, "Bears score")
    second = await run_web_search(deps, " bears  score ")
    assert first == second
    assert len(calls) == 1
    assert "Bears 27" in first and "Source: https://scores.example/bears" in first
    assert deps.tools_invoked == ["search_web"]
    memory.close()
