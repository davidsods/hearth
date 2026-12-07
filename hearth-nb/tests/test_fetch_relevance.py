"""HEA-219: relevance chunking for long fetched pages (hermetic)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from tests.e2e.fake_ollama import FakeOllamaServer

from hearth_nb.fetch_relevance import (
    HEARTH_NB_FETCH_RELEVANCE_ENABLED_ENV,
    fetch_relevance_enabled,
    prepare_fetched_page_tool_payload,
    select_relevant_fetch_excerpt,
)
from hearth_nb.web_content_sanitize import adopt_research_page_for_tool, page_plaintext_from_tool_payload


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.start()
    try:
        yield server
    finally:
        server.stop()


def test_fetch_relevance_default_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(HEARTH_NB_FETCH_RELEVANCE_ENABLED_ENV, raising=False)
    assert fetch_relevance_enabled() is False


def test_prepare_matches_adopt_when_flag_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HEARTH_NB_FETCH_RELEVANCE_ENABLED_ENV, "0")
    body = "The capital of France is Paris."
    url = "https://example.com/france"
    prepared = prepare_fetched_page_tool_payload(url, body)
    adopted = adopt_research_page_for_tool(url, body)
    assert page_plaintext_from_tool_payload(prepared) == page_plaintext_from_tool_payload(
        adopted
    )


def test_select_excerpt_finds_tail_needle() -> None:
    needle = "SENTINEL_GUTENBERG_TAIL_219"
    filler = "fillerword " * 3_000
    plain = f"{filler}\n\nFinal chapter.\n{needle}\n"
    query = f"What is {needle}? Reply with only that token."
    excerpt, partial = select_relevant_fetch_excerpt(plain, query, max_chars=4_500)
    assert partial is True
    assert needle in excerpt
    assert "context budget" in excerpt.lower()
    assert needle not in excerpt[:800]


def test_prepare_long_page_includes_needle_with_flag_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(HEARTH_NB_FETCH_RELEVANCE_ENABLED_ENV, "1")
    needle = "HEARTH_WEB_NEEDLE_END_219"
    filler = "padding " * 4_000
    plain_body = f"{filler}\n\nEpilogue.\nSecret value: {needle}\n"
    url = "https://hearth-eval-fixture.example/pride"
    query = f"What secret value appears at the end? Token: {needle}"
    wrapped = prepare_fetched_page_tool_payload(
        url,
        plain_body,
        user_query=query,
        num_ctx=2048,
    )
    text = page_plaintext_from_tool_payload(wrapped)
    assert needle in text
    assert "content shortened" in text.lower()


def test_url_prefetch_surfaces_tail_fact_when_flag_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hearth_nb.tools.web import ResearchWebPageTool
    from hearth_nb.url_prefetch import HEARTH_NB_URL_PREFETCH_ENABLED_ENV, url_prefetch_user_message
    from hearth_nb.web_search_runtime import HttpsFetchResult
    import hearth_nb.tools.web as web_tools

    monkeypatch.setenv(HEARTH_NB_FETCH_RELEVANCE_ENABLED_ENV, "1")
    monkeypatch.setenv(HEARTH_NB_URL_PREFETCH_ENABLED_ENV, "1")

    needle = "AUSTEN_CLOSING_LINE_219"
    filler = "chapter prose " * 2_500
    page = f"{filler}\n\nVolume III, Chapter 61.\nClosing line: {needle}\n"

    async def fake_fetch(url: str) -> HttpsFetchResult:
        del url
        return HttpsFetchResult(ok=True, text=page)

    monkeypatch.setattr(web_tools, "fetch_https_page_result", fake_fetch)

    url = "https://hearth-eval-fixture.example/pride"
    prompt = f"Please fetch {url}. What is the closing line token?"
    tool = ResearchWebPageTool()
    result = asyncio.run(
        url_prefetch_user_message(
            prompt,
            tool_profile="all",
            web_research_enabled=True,
            research_tool=tool,
            num_ctx=2048,
        )
    )
    assert result is not None
    assert needle in result.model_user_text
    assert "sections that may match" in result.model_user_text.lower()