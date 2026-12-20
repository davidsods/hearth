"""HEA-372: URL prefetch shares the private-source and cancellation vetoes with text routing."""

from __future__ import annotations

import asyncio

import pytest

from hearth_nb.intent_router import TurnIntent, classify_turn_intent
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


_VETOED = [
    "Look up my flight confirmation at https://example.com/confirmation.",
    "Look it up in our wiki:\nhttps://wiki.example.com/secret\nAlso check the weather.",
    "The details are in our wiki:\nhttps://wiki.example.com/p\nAlso look up the latest news.",
    "Fetch https://example.com/a and summarize it. You don't need to open it.",
    "Here is the article https://example.com/a but don't open the article.",
    "Summarize https://example.com/a. Don't look it up.",
    "Don\u2019t look it up. Summarize https://example.com/a.",
    "Look it up in my notes. https://example.com/a",
]

_ALLOWED = [
    "Please fetch https://hearth-eval-fixture.example/doc and summarize it.",
    "what does https://example.com/page say?",
    "Fetch https://example.com/a. Don't worry about formatting.",
    "Summarize https://example.com/a. Don't open the attachment.",
    "Fetch https://example.com/a. Don't search for related pages.",
    "Look up the weather at https://example.com/weather",
    "Check https://example.com/a and tell me if I need to open it.",
    'Summarize https://example.com/a. The note says "don\'t open it".',
]


@pytest.fixture(autouse=True)
def _prefetch_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HEARTH_NB_URL_PREFETCH_ENABLED_ENV, "1")


@pytest.mark.parametrize("text", _VETOED)
def test_private_source_and_cancellation_veto_url_prefetch(text: str) -> None:
    out, urls = _prefetch(text)
    assert out is None
    assert urls == []
    assert classify_turn_intent(text) != TurnIntent.WEB_RESEARCH


@pytest.mark.parametrize("text", _ALLOWED)
def test_plain_url_turns_still_prefetch(text: str) -> None:
    out, urls = _prefetch(text)
    assert out is not None
    assert len(urls) == 1
    assert classify_turn_intent(text) == TurnIntent.WEB_RESEARCH


_HEA372_VETOED_REVIEW = [
    'Look it up in our wiki:\n"https://wiki.example.com/secret"\nAlso check the weather.',
    "Look it up in our wiki:\n<https://wiki.example.com/secret>",
    "Look up the vacation policy in the employee handbook: https://example.com/h",
    "Don't open https://example.com/a",
    "You don't need to look it up: https://example.com/a",
    "Summarize https://example.com/a. Stop looking it up.",
]

_HEA372_ALLOWED_REVIEW = [
    "Plan dinners from this recipe https://example.com/recipe. I don't have to open it myself.",
    "Use your browser to open https://example.com/a. Don't open this attachment.",
    "Don't look it up. Actually, please look it up on the web at https://example.com/a",
    "Look it up at https://example.com/notes",
]


@pytest.mark.parametrize("text", _HEA372_VETOED_REVIEW)
def test_review_private_links_and_cancellations_veto_url_prefetch(text: str) -> None:
    out, urls = _prefetch(text)
    assert out is None
    assert urls == []


@pytest.mark.parametrize("text", _HEA372_ALLOWED_REVIEW)
def test_review_unrelated_notes_and_later_requests_still_prefetch(text: str) -> None:
    out, urls = _prefetch(text)
    assert out is not None
    assert len(urls) == 1
    assert classify_turn_intent(text) == TurnIntent.WEB_RESEARCH
