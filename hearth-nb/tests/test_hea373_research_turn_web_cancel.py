"""HEA-373: explicit lookup cancellation skips web research and its fallback."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nanobot.providers.base import LLMResponse

from hearth_nb import app, research_turn, trip_planning
from hearth_nb.intent_router import TurnIntent, classify_turn_intent, resolve_turn_route
from hearth_nb.tools import web
from hearth_nb.turn_policy import TurnRoute


@pytest.fixture(autouse=True)
def enable_research(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_RESEARCH_ENABLED", "1")
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")


@pytest.fixture
def web_calls(monkeypatch):
    plan = AsyncMock(return_value=["first question", "second question", "third question"])
    search = AsyncMock(return_value="Search results:\n")
    fetch = AsyncMock(side_effect=AssertionError("unexpected page fetch"))
    monkeypatch.setattr(research_turn, "_plan_sub_questions", plan)
    monkeypatch.setattr(research_turn, "search_web", search)
    monkeypatch.setattr(web, "search_web", search)
    monkeypatch.setattr(research_turn, "fetch_https_page_result", fetch)
    monkeypatch.setattr(web, "fetch_https_page_result", fetch)
    return SimpleNamespace(plan=plan, search=search, fetch=fetch)


@pytest.mark.parametrize("prompt", [
    "Research how sundials work.",
    "Research why people don't search the web anymore",
    "Research the history of search engines",
])
def test_research_topics_still_search(prompt, tmp_path, web_calls):
    assert classify_turn_intent(prompt) == TurnIntent.MULTI_STEP_RESEARCH
    settings = SimpleNamespace(data_dir=tmp_path)
    result = asyncio.run(research_turn.apply_research_turn_early_reply(prompt, settings=settings))
    assert result is not None
    web_calls.search.assert_awaited()


@pytest.mark.parametrize("prompt", [
    "Research sundials. Don't search the web.",
    "Research the history of search engines, but don't look it up.",
])
def test_cancelled_research_skips_early_reply_and_direct_run(prompt, tmp_path, web_calls):
    assert classify_turn_intent(prompt) == TurnIntent.QUESTION_NO_TOOLS
    settings = SimpleNamespace(data_dir=tmp_path)
    assert asyncio.run(research_turn.apply_research_turn_early_reply(prompt, settings=settings)) is None
    result = asyncio.run(research_turn.run_research_turn(prompt, settings=settings))
    assert not result.ok
    web_calls.plan.assert_not_called()
    web_calls.search.assert_not_called()
    web_calls.fetch.assert_not_called()


@pytest.mark.parametrize("mode", ["deterministic", "hybrid", "ollama"])
@pytest.mark.parametrize("research_enabled", ["0", "1"])
@pytest.mark.parametrize("model_intent", [None, TurnIntent.FILE_LOCAL])
def test_cancelled_research_preserves_file_route(mode, research_enabled, model_intent, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_RESEARCH_ENABLED", research_enabled)
    monkeypatch.setattr(
        "hearth_nb.intent_router_ollama.classify_turn_intent_ollama",
        AsyncMock(return_value=model_intent),
    )

    route = asyncio.run(resolve_turn_route(
        "Research how to find a file on my Mac. Don't search the web.",
        SimpleNamespace(intent_router_mode=mode),
    ))

    assert route == TurnRoute(
        tool_profile="no_web",
        tool_allowlist=frozenset({"search_local_files"}),
        turn_intent=TurnIntent.FILE_LOCAL,
    )


@pytest.mark.parametrize("mode", ["deterministic", "hybrid", "ollama"])
@pytest.mark.parametrize(("prompt", "research_enabled"), [
    ("Research the history of search engines. Don't search the web.", "0"),
    ("Research the history of search engines. Don't search the web.", "1"),
    ("Find flights from Boston to Austin, but don’t look it up.", "0"),
])
def test_cancelled_research_answers_through_normal_chat(
    mode, prompt, research_enabled, tmp_path, monkeypatch, web_calls
):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", mode)
    monkeypatch.setenv("HEARTH_NB_RESEARCH_ENABLED", research_enabled)
    monkeypatch.setenv("HEARTH_NB_TRIP_PLANNING_ENABLED", "1")
    if prompt.startswith("Find flights"):
        # This phrasing is eligible for the trip lane even with general research off.
        assert trip_planning.trip_research_requested(prompt)

    monkeypatch.setattr(
        "hearth_nb.intent_router_ollama.classify_turn_intent_ollama",
        AsyncMock(return_value=TurnIntent.WEB_RESEARCH),
    )
    answer = "I can answer from general knowledge."
    model_reply = AsyncMock(return_value=LLMResponse(content=answer))
    monkeypatch.setattr(app.HearthOllamaProvider, "chat", model_reply)
    monkeypatch.setattr(app.HearthOllamaProvider, "chat_stream", model_reply)
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    reply = asyncio.run(app.chat(
        prompt, system_prompt="Answer the user's question.",
        tool_pool=[web.SearchWebTool(), web.ResearchWebPageTool()],
    ))

    trace = app.current_turn()
    assert trace is not None
    assert trace.turn_intent == TurnIntent.QUESTION_NO_TOOLS.value
    assert trace.tools_offered == []
    assert trace.tools_invoked == []
    assert reply == answer
    model_reply.assert_awaited_once()
    web_calls.plan.assert_not_called()
    web_calls.search.assert_not_called()
    web_calls.fetch.assert_not_called()
