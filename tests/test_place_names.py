"""Place abbreviation expansion and wrong-city rejection for web search (HEA-82 / HEA-83)."""

from __future__ import annotations

from pathlib import Path

import pytest

from hearth_daemon.place_names import (
    expand_place_abbreviations,
    filter_excerpts_by_place,
    mentions_place,
    places_in_text,
)
from hearth_daemon.research_url_policy import search_query_keywords
from hearth_daemon.tools import web_search_retry as retry_mod


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("weather SF tomorrow", "weather San Francisco, CA tomorrow"),
        ("weather in sf tomorrow", "weather in San Francisco, CA tomorrow"),
        ("forecast for NYC this weekend", "forecast for New York, NY this weekend"),
        ("weather in LA today", "weather in Los Angeles, CA today"),
        ("weather in DC", "weather in Washington, DC"),
        ("restaurants in PHX", "restaurants in Phoenix, AZ"),
        ("weather in CHI", "weather in Chicago, IL"),
        # Already explicit: never double-expand.
        ("weather in Washington, DC", "weather in Washington, DC"),
        ("weather in San Francisco, CA", "weather in San Francisco, CA"),
        # Not place contexts: leave brand/team names alone.
        ("latest DC Comics movie", "latest DC Comics movie"),
        ("LA Lakers score", "LA Lakers score"),
        ("what is a sea shanty", "what is a sea shanty"),
    ],
)
def test_expand_place_abbreviations(text: str, expected: str) -> None:
    assert expand_place_abbreviations(text) == expected


def test_keyword_query_expands_sf_and_keeps_intent() -> None:
    query = search_query_keywords("weather in SF tomorrow")
    assert query == "weather San Francisco, CA tomorrow"


def test_attempt_queries_all_carry_expanded_place() -> None:
    queries = retry_mod.search_attempt_queries("weather in SF tomorrow")
    assert queries[0] == "weather San Francisco, CA tomorrow"
    assert all("San Francisco" in q for q in queries)
    assert not any(" SF" in q for q in queries)


def test_places_in_text_abbreviation_and_phrase() -> None:
    sf = places_in_text("weather in SF tomorrow")
    assert [p.terms for p in sf] == [("san francisco",)]
    austin = places_in_text("what's the weather in Austin, TX today")
    assert [p.terms for p in austin] == [("austin",)]
    lower = places_in_text("weather in fort mohave tomorrow")
    assert [p.terms for p in lower] == [("fort mohave",)]
    assert places_in_text("who won the most recent F1 race") == []


def test_mentions_place_and_filter_reject_wrong_city() -> None:
    places = places_in_text("weather in SF tomorrow")
    wrong = ("https://weather.example/fort-mohave-az", "Fort Mohave, AZ: sunny, high near 88F.")
    right = (
        "https://weather.example/san-francisco-ca",
        "San Francisco, CA: partly cloudy, high near 64F.",
    )
    slug_only = ("https://weather.example/weather/san-francisco-ca/94103", "Partly cloudy, 64F")
    assert not mentions_place(*wrong, places)
    assert mentions_place(*right, places)
    assert mentions_place(*slug_only, places)
    assert filter_excerpts_by_place([wrong, right], places) == [right]
    assert filter_excerpts_by_place([wrong], []) == [wrong]


def test_needs_retry_when_excerpts_are_wrong_city() -> None:
    places = places_in_text("weather in SF tomorrow")
    url = "https://weather.example/fort-mohave-az"
    excerpts = [(url, "Fort Mohave weather tomorrow: sunny with a high near 88F.")]
    assert retry_mod.search_needs_retry(
        [url], excerpts, query="weather San Francisco, CA tomorrow", user_text="weather in SF tomorrow", places=places
    )
    right = [("https://weather.example/san-francisco-ca", "San Francisco weather tomorrow: 64F.")]
    assert not retry_mod.search_needs_retry(
        [right[0][0]], right, query="weather San Francisco, CA tomorrow", user_text="weather in SF tomorrow", places=places
    )


def test_latest_results_retry_adds_current_year() -> None:
    queries = retry_mod.search_attempt_queries("who won the most recent F1 race")
    assert queries[0] == "F1 race recent"  # unchanged first attempt
    import datetime

    assert str(datetime.date.today().year) in queries[2]
    assert "winner" in queries[2].lower()
    latest = retry_mod.search_attempt_queries("what are the latest F1 results")
    assert str(datetime.date.today().year) in latest[-1]
    assert "f1" in latest[-1].lower()


def _deps(tmp_path: Path, text: str):  # noqa: ANN202
    from hearth_daemon.agent import AgentDeps
    from hearth_daemon.approvals import ApprovalGate
    from hearth_daemon.memory import MemoryStore
    from hearth_daemon.skills.registry import SkillRegistry

    memory = MemoryStore(tmp_path / "hearth.db")
    deps = AgentDeps(
        memory=memory,
        approvals=ApprovalGate(memory),
        skills=SkillRegistry(memory, tmp_path / "skills"),
        chat_id="1",
        user_turn_text=text,
        tools_invoked=[],
    )
    return memory, deps


@pytest.mark.asyncio
async def test_sf_weather_retries_with_expanded_query_and_drops_wrong_city(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hearth_daemon.tools.web_research as web_research_mod
    import hearth_daemon.tools.web_search as web_search_mod
    from hearth_daemon.tools.web_search_turn import run_web_search

    calls: list[str] = []

    async def search(query: str, *, max_results: int = 5, client=None) -> list[str]:
        calls.append(query)
        if "San Francisco" in query:
            return ["https://weather.example/san-francisco-ca"]
        return ["https://weather.example/fort-mohave-az"]

    async def fetch(url: str, max_bytes: int = 0, **_: object) -> str:
        if "san-francisco" in url:
            return "San Francisco, CA weather tomorrow: partly cloudy, high near 64F, low 54F."
        return "Fort Mohave, AZ weather tomorrow: sunny, high near 88F, low 61F."

    monkeypatch.setattr(web_search_mod, "search_web_urls", search)
    monkeypatch.setattr(web_research_mod, "fetch_page_text", fetch)
    memory, deps = _deps(tmp_path, "weather in SF tomorrow")
    result = await run_web_search(deps, "weather SF tomorrow")
    assert calls[0] == "weather San Francisco, CA tomorrow"
    assert "San Francisco" in result
    assert "Fort Mohave" not in result
    assert deps.web_search_sources == ["https://weather.example/san-francisco-ca"]
    memory.close()


@pytest.mark.asyncio
async def test_sf_weather_all_wrong_city_is_honest_not_grounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hearth_daemon.tools.web_research as web_research_mod
    import hearth_daemon.tools.web_search as web_search_mod
    from hearth_daemon.tools.web_search_turn import NOT_GROUNDED_PREFIX, run_web_search

    calls: list[str] = []

    async def search(query: str, *, max_results: int = 5, client=None) -> list[str]:
        calls.append(query)
        return ["https://weather.example/fort-mohave-az"]

    async def fetch(url: str, max_bytes: int = 0, **_: object) -> str:
        return "Fort Mohave, AZ weather tomorrow: sunny, high near 88F, low 61F."

    monkeypatch.setattr(web_search_mod, "search_web_urls", search)
    monkeypatch.setattr(web_research_mod, "fetch_page_text", fetch)
    memory, deps = _deps(tmp_path, "weather in SF tomorrow")
    result = await run_web_search(deps, "weather SF tomorrow")
    assert len(calls) == 3
    assert all("San Francisco, CA" in c for c in calls)
    assert result.startswith(NOT_GROUNDED_PREFIX)
    assert "Fort Mohave" not in result
    assert deps.web_search_sources == []
    assert deps.web_search_grounding_failed is True
    memory.close()


@pytest.mark.parametrize(
    "model_reply",
    [
        'I couldn\'t find a reliable answer. I\'ll try again. {"name": "search_web", "parameters": {"query":"San Francisco weather tomorrow"}}',
        "I couldn’t find a reliable answer. Let me try again.",
    ],
)
def test_grounding_failed_reply_never_leaks_tool_call_or_retry_promise(model_reply: str) -> None:
    from hearth_daemon.web_turn_reply import finalize_web_turn_reply

    out = finalize_web_turn_reply(
        "weather in SF tomorrow",
        model_reply,
        tools_invoked=["search_web"],
        research_tool_error=False,
        web_search_grounding_failed=True,
    )
    assert "search_web" not in out and "try again" not in out.lower()
    assert "couldn't find a reliable answer" in out
