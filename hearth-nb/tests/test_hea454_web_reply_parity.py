"""HEA-454: unrelated pages are not cited, titles and URLs stay clean."""

import asyncio

import pytest

from hearth_nb.fetch_relevance import bind_fetch_turn_context, reset_fetch_turn_context
from hearth_nb.tools import web
from hearth_nb.web_content_sanitize import sanitize_search_web_tool_body
from hearth_nb.web_grounding import NOT_GROUNDED_TOOL_RESULT, page_answers_query
from hearth_nb.web_search_runtime import HttpsFetchResult
from hearth_nb.web_turn_context import _NOT_GROUNDED_MARKERS, _note_page_source


@pytest.mark.parametrize("user, search, page, expected", [
    ("what's the weather in San Francisco tomorrow", "San Francisco weather",
     "San is a Spanish title meaning saint.", False),
    ("weather in SF tomorrow", "SF weather", "Fort Mohave, AZ weather tomorrow: sunny.", False),
    ("weather in SF tomorrow", "SF weather", "San Francisco weather: fog, high of 61F.", True),
    ("who won the most recent F1 race", "latest F1 race winner",
     "Most means the greatest amount or the majority.", False),
    ("Use the web to find who wrote Pride and Prejudice.", "Pride and Prejudice author",
     "Pride and Prejudice is a novel by Jane Austen.", True),
    ("check that again", "capital of France", "Paris is the capital of France.", True),
])
def test_page_grounding(user, search, page, expected):
    assert page_answers_query(
        "https://example.test/x", page, user_query=user, search_query=search,
    ) is expected


@pytest.mark.parametrize("page, grounded", [
    ("Most means the greatest amount or the majority.", False),
    ("The F1 race was won by a synthetic driver.", True),
])
def test_search_tool_withholds_unrelated_pages(monkeypatch, page, grounded):
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_SEARCH_READS_PAGE_ENABLED", "1")
    url = "https://hearth-eval-search.example/page"

    async def fake_search(_query):
        return f"Search results:\n{url}"

    async def fake_fetch(_url):
        return HttpsFetchResult(ok=True, text=page, final_url=url)

    monkeypatch.setattr(web, "search_web", fake_search)
    monkeypatch.setattr(web, "fetch_https_page_result", fake_fetch)

    async def run():
        tokens = bind_fetch_turn_context(user_query="who won the most recent F1 race", num_ctx=8192)
        try:
            return str(await web.SearchWebTool().execute("F1 race winner"))
        finally:
            reset_fetch_turn_context(tokens)

    result = asyncio.run(run())

    if grounded:
        assert f"Content from {url}:" in result
    else:
        assert result == NOT_GROUNDED_TOOL_RESULT
        assert any(marker in result.lower() for marker in _NOT_GROUNDED_MARKERS)


def test_fence_nonce_is_not_page_text():
    page = (
        "Content from https://example.test/x:\n\nHEARTH_UNTRUSTED_PAGE_START:aaf1aaaaaaaaaaaa\n"
        "Most means the majority.\nHEARTH_UNTRUSTED_PAGE_END:aaf1aaaaaaaaaaaa"
    )
    assert not page_answers_query(
        "https://example.test/x", page, user_query="f1 winner", search_query="f1 winner",
    )


def test_source_url_has_no_stray_colon_and_keeps_page_title():
    url = "https://hearth-eval-search.example/france"
    body = sanitize_search_web_tool_body(
        f"Search results:\n{url}\n\nContent from {url}:\n\nTitle: France facts\nParis is the capital."
    )
    assert f"Content from {url}:\n" in body and f"{url}::" not in body
    sources, titles = [], {}
    _note_page_source(url=url, content=body[body.index("Content from"):], sources=sources, titles=titles)
    assert titles[url] == "France facts"
