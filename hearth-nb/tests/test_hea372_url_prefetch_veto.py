"""HEA-372: URL prefetch shares the private-source and cancellation vetoes with text routing."""

from __future__ import annotations

import asyncio

import pytest

from hearth_nb.intent_router import TurnIntent, classify_turn_intent, route_from_intent
from hearth_nb.tools.web import ResearchWebPageTool
from hearth_nb.url_prefetch import HEARTH_NB_URL_PREFETCH_ENABLED_ENV, url_prefetch_user_message


class _RecordingTool(ResearchWebPageTool):
    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []

    async def execute(self, url: str) -> object:
        self.urls.append(url)
        from nanobot.agent.tools.base import ToolResult

        return ToolResult(f"Content from {url}:\n\npage body")


def _prefetch(text: str) -> tuple[object, list[str]]:
    tool = _RecordingTool()
    out = asyncio.run(
        url_prefetch_user_message(
            text, tool_profile="all", web_research_enabled=True, research_tool=tool
        )
    )
    return out, tool.urls


def _assert_vetoed(text: str) -> None:
    out, urls = _prefetch(text)
    assert out is None
    assert urls == []
    assert classify_turn_intent(text) != TurnIntent.WEB_RESEARCH


def _assert_fetched(text: str) -> None:
    out, urls = _prefetch(text)
    assert out is not None
    assert len(urls) == 1
    assert classify_turn_intent(text) == TurnIntent.WEB_RESEARCH


_VETOED = [
    # Ticket examples: private sources.
    "Look up my flight confirmation at https://example.com/confirmation.",
    "Look it up in our wiki:\nhttps://wiki.example.com/secret\nAlso check the weather.",
    "The details are in our wiki:\nhttps://wiki.example.com/p\nAlso look up the latest news.",
    'Look it up in our wiki:\n"https://wiki.example.com/secret"\nAlso check the weather.',
    "Look it up in my notes. https://example.com/a",
    "Look it up in my notes. Don't search the web. Here's the reference: https://example.com.",
    # Ticket examples: explicit open/lookup cancellations.
    "Fetch https://example.com/a and summarize it. You don't need to open it.",
    "Here is the article https://example.com/a but don't open the article.",
    "Summarize https://example.com/a. Don't look it up.",
    "Don\u2019t look it up. Summarize https://example.com/a.",
    "Don't open https://example.com/a",
    # Architecture ruling #3: cancellations main's lookup veto already recognizes.
    "Summarize https://example.com/a. Don't look up the article.",
    "Summarize https://example.com/a. Never mind looking it up.",
    "Don't open 'the article'. https://example.com/a",
    'Summarize https://example.com/a. Don\'t open "the article".',
    "Look up used bikes at https://example.com/bikes. Don't search for used bikes.",
    "Summarize https://example.com/a. Stop looking it up.",
    # Architecture ruling #1: cancellation stays sticky for the turn.
    "Don't open https://example.com/a. Instead, open https://example.com/b",
    "Summarize https://example.com/a. Don't look it up. Instead, tell me how to open it.",
    "Summarize https://example.com/a. Don\u2019t look it up. Instead, check our conversation.",
]

_ALLOWED = [
    "Please fetch https://hearth-eval-fixture.example/doc and summarize it.",
    "what does https://example.com/page say?",
    "Fetch https://example.com/a. Don't worry about formatting.",
    "Summarize https://example.com/a. Don't open the attachment.",
    "Look up the weather at https://example.com/weather",
    "Check https://example.com/a and tell me if I need to open it.",
    'Summarize https://example.com/a. The note says "don\'t open it".',
    "Look it up at https://example.com/notes",
    # Architecture ruling #5: requested output format is not a private source.
    "Look it up at https://example.com/notes and give me notes",
    # Architecture ruling #4: first-person and unrelated-object wording is not a cancellation.
    "Plan dinners from this recipe https://example.com/recipe. So I personally don't have to open it myself.",
    "Use your browser to open https://example.com/a. Don't open this spreadsheet.",
    "Use your browser to open https://example.com/a. Don't open this attachment.",
]


@pytest.fixture(autouse=True)
def _prefetch_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HEARTH_NB_URL_PREFETCH_ENABLED_ENV, "1")


@pytest.mark.parametrize("text", _VETOED)
def test_private_source_and_cancellation_veto_url_prefetch(text: str) -> None:
    _assert_vetoed(text)


@pytest.mark.parametrize("text", _ALLOWED)
def test_plain_url_turns_still_prefetch(text: str) -> None:
    _assert_fetched(text)


def test_shared_predicate_delegates_to_main_lookup_helpers() -> None:
    from hearth_nb import turn_policy

    for text in (
        "Summarize https://example.com/a. Don't look up the article.",
        "Summarize https://example.com/a. Never mind looking it up.",
        "Look up used bikes at https://example.com/bikes. Don't search for used bikes.",
    ):
        assert turn_policy._lookup_cancel_clause(text)
        assert turn_policy.web_lookup_vetoed(text)


def test_meal_recipe_link_with_first_person_note_still_parses_and_fetches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hearth_nb.meal_planning import meal_request

    monkeypatch.setenv("HEARTH_NB_MEAL_PLANNING_ENABLED", "1")
    base = "Turn this recipe at https://example.com/recipe into a grocery list"
    request = meal_request(base)
    assert request is not None
    assert request.urls == frozenset({"https://example.com/recipe"})
    text = base + ". So I personally don't have to open it myself."
    out, urls = _prefetch(text)
    assert out is not None
    assert urls == ["https://example.com/recipe"]


def test_browser_request_with_unrelated_dont_open_keeps_browser_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    text = "Use your browser to open https://example.com/a. Don't open this spreadsheet."
    route = route_from_intent(text)
    assert route.turn_intent == TurnIntent.WEB_RESEARCH
    assert "browser_open" in (route.tool_allowlist or ())
