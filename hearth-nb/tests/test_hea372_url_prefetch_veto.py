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
