"""Retry variants, homepage deprioritization, and citation rules for web pre-search."""

from __future__ import annotations

from pathlib import Path

import pytest

_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "web_search"
from pydantic_ai.models.test import TestModel

from hearth_daemon.session import ensure_web_sources_cited
from hearth_daemon.tools import web_search_retry as retry_mod
from hearth_daemon.tools.web_search_turn import run_web_search


def test_news_retry_query_keeps_the_subject() -> None:
    queries = retry_mod.search_attempt_queries("What is the latest news about NASA?")
    assert queries
    assert "nasa" in queries[-1].lower()
    assert "news" in queries[-1].lower()


def test_search_attempt_queries_f1_and_macos() -> None:
    f1 = retry_mod.search_attempt_queries("who won the most recent F1 race")
    assert f1[0] == "F1 race recent"
    assert "who won" in f1[1].lower() or "f1" in f1[1].lower()
    assert "winner" in f1[2].lower() or "results" in f1[2].lower()

    mac = retry_mod.search_attempt_queries("what's the latest macOS release")
    assert mac[-1].lower().count("macos") >= 1
    assert "apple" in mac[-1].lower()


def test_homepage_only_urls_trigger_retry() -> None:
    assert retry_mod.search_needs_retry(
        ["https://www.formula1.com/", "https://www.foxnews.com/"],
        [("https://www.formula1.com/", "Welcome to Formula 1.")],
        query="F1 race recent",
    )
    assert not retry_mod.search_needs_retry(
        ["https://www.formula1.com/en/results.html"],
        [
            (
                "https://www.formula1.com/en/results.html",
                "Race results: Max Verstappen won the Abu Dhabi Grand Prix.",
            )
        ],
        query="F1 race recent",
    )


def test_fixture_html_excerpts_f1_and_macos() -> None:
    from hearth_daemon.tools import search_excerpts

    f1_home = (_FIXTURES / "f1_homepage.html").read_text(encoding="utf-8")
    f1_res = (_FIXTURES / "f1_race_result.html").read_text(encoding="utf-8")
    home_excerpt = search_excerpts.relevant_excerpt(f1_home, "F1 race recent")
    result_excerpt = search_excerpts.relevant_excerpt(f1_res, "F1 race recent results winner")
    assert "calendar" in home_excerpt.lower() or "formula 1" in home_excerpt.lower()
    assert "norris" in result_excerpt.lower() or "verstappen" in result_excerpt.lower()
    assert search_excerpts.excerpts_ground_search("F1 race recent", [("http://x", result_excerpt)])

    news_home = (_FIXTURES / "macos_news_home.html").read_text(encoding="utf-8")
    apple = (_FIXTURES / "macos_apple_release.html").read_text(encoding="utf-8")
    assert not search_excerpts.excerpts_ground_search(
        "latest macOS release", [("https://foxnews.com/", news_home)]
    )
    apple_excerpt = search_excerpts.relevant_excerpt(apple, "macOS release version Apple")
    assert "tahoe" in apple_excerpt.lower() or "macos" in apple_excerpt.lower()


def test_ensure_web_sources_strips_on_not_found() -> None:
    reply = (
        "I could not find a reliable answer.\n\n"
        "Sources: https://apnews.com, https://foxnews.com"
    )
    out = ensure_web_sources_cited(reply, sources=["https://apnews.com/"], research_tool_error=False)
    assert "sources:" not in out.lower()
    assert "apnews" not in out.lower()

    grounded = ensure_web_sources_cited(
        "It will be 62F tomorrow (accuweather.com).",
        sources=["https://www.accuweather.com/x"],
        research_tool_error=False,
    )
    assert "accuweather" in grounded.lower()


@pytest.mark.asyncio
async def test_run_web_search_retries_after_homepages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hearth_daemon.tools.web_research as web_research_mod
    import hearth_daemon.tools.web_search as web_search_mod
    from hearth_daemon.agent import AgentDeps
    from hearth_daemon.approvals import ApprovalGate
    from hearth_daemon.memory import MemoryStore
    from hearth_daemon.skills.registry import SkillRegistry

    calls: list[str] = []

    async def search(query: str, *, max_results: int = 5, client=None) -> list[str]:
        calls.append(query)
        if "winner" in query.lower() or query.lower().startswith("who won"):
            return ["https://www.formula1.com/en/results/2025/abu-dhabi/race-result.html"]
        return ["https://www.formula1.com/", "https://www.formula1.com/en.html"]

    async def fetch(url: str, max_bytes: int = 0, **_: object) -> str:
        if "race-result" in url:
            return "Race Result\nLando Norris won the 2025 Abu Dhabi Grand Prix."
        return "Formula 1 Home\nCalendar\nTickets"

    monkeypatch.setattr(web_search_mod, "search_web_urls", search)
    monkeypatch.setattr(web_research_mod, "fetch_page_text", fetch)

    memory = MemoryStore(tmp_path / "hearth.db")
    deps = AgentDeps(
        memory=memory,
        approvals=ApprovalGate(memory),
        skills=SkillRegistry(memory, tmp_path / "skills"),
        chat_id="1",
        user_turn_text="who won the most recent F1 race",
        tools_invoked=[],
    )
    result = await run_web_search(deps, "F1 race recent")
    assert len(calls) >= 2
    assert "Norris" in result or "Grand Prix" in result
    assert deps.web_search_sources and "race-result" in deps.web_search_sources[0]
    memory.close()


@pytest.mark.asyncio
async def test_presearch_f1_retries_from_homepage_fixtures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_daemon.agent import build_agent
    from hearth_daemon.approvals import ApprovalGate, register_default_executors
    from hearth_daemon.config import Settings
    from hearth_daemon.memory import MemoryStore
    from hearth_daemon.session import ConversationService
    from hearth_daemon.skills.registry import SkillRegistry
    import hearth_daemon.tools.web_research as web_research_mod
    import hearth_daemon.tools.web_search as web_search_mod

    calls: list[str] = []

    async def search(query: str, *, max_results: int = 5, client=None) -> list[str]:
        calls.append(query)
        if "apple" in query.lower() and "release" in query.lower():
            return ["https://www.apple.com/os/macos/"]
        if "winner" in query.lower():
            return ["https://www.formula1.com/en/results/latest/race-result.html"]
        return ["https://www.formula1.com/"]

    async def fetch(url: str, max_bytes: int = 0, **_: object) -> str:
        path = url.lower()
        if "race-result" in path:
            return "Grand Prix race winner: Oscar Piastri."
        if "apple.com" in path:
            return "macOS Tahoe 26 is the latest macOS release."
        return "Formula 1 — official home of F1 racing."

    monkeypatch.setattr(web_search_mod, "search_web_urls", search)
    monkeypatch.setattr(web_research_mod, "fetch_page_text", fetch)

    settings = Settings(data_dir=tmp_path / "cfg", HEARTH_OLLAMA_MODEL="llama3.2")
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
    model = TestModel(call_tools=[], custom_output_text="Oscar Piastri won (formula1.com).")
    turn = await service.handle_turn("c1", "who won the most recent F1 race", model_override=model)
    assert len(calls) >= 2
    assert "sources:" in turn.reply.lower() or "formula1" in turn.reply.lower()
    memory.close()