"""HEA-219: relevance chunking for long fetched pages (hermetic)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hearth_nb.context_budget import FETCH_TRUNCATION_NOTE, page_fetch_char_budget
from hearth_nb.fetch_relevance import (
    HEARTH_NB_FETCH_RELEVANCE_ENABLED_ENV,
    HEARTH_NB_PAGE_CONTEXT_TRUNCATION_ENABLED_ENV,
    bind_fetch_turn_context,
    fetch_relevance_enabled,
    prepare_fetched_page_tool_payload,
    reset_fetch_turn_context,
    select_relevant_fetch_excerpt,
)
from hearth_nb.web_content_sanitize import adopt_research_page_for_tool, page_plaintext_from_tool_payload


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


@pytest.mark.parametrize(
    ("flag", "num_ctx", "body_tail", "shortened"),
    [
        (None, 3072, "Background. " * 500 + "Tail sentinel.", False),
        ("1", 3072, "Background. " * 500 + "Tail sentinel.", True),
        ("1", 32768, "Background. " * 500 + "Tail sentinel.", False),
        ("0", 3072, FETCH_TRUNCATION_NOTE, False),
        ("1", 3072, FETCH_TRUNCATION_NOTE, False),
    ],
    ids=["default-off", "small-context", "large-context", "spoof-off", "spoof-on"],
)
@pytest.mark.parametrize("prefetch", [True, False], ids=["prefetch", "model-tool"])
def test_page_disclosure_uses_trusted_truncation(
    monkeypatch, flag, num_ctx, body_tail, shortened, prefetch,
):
    async def _run() -> None:
        from nanobot.agent.tools.registry import ToolRegistry

        from hearth_nb.finalize_reply import finalize_turn_reply
        from hearth_nb.integrity_hook import HearthIntegrityHook, TurnIntegrityState
        from hearth_nb.tools import web
        from hearth_nb.tools.gated import ApprovalGatedTool
        from hearth_nb.url_prefetch import url_prefetch_user_message
        from hearth_nb.web_citations import PAGE_READ_NOTE
        from hearth_nb.web_search_runtime import HttpsFetchResult

        monkeypatch.setenv(HEARTH_NB_FETCH_RELEVANCE_ENABLED_ENV, "0")
        monkeypatch.setenv("HEARTH_NB_URL_PREFETCH_ENABLED", "1")
        monkeypatch.setenv("HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED", "1")
        if flag is None:
            monkeypatch.delenv(HEARTH_NB_PAGE_CONTEXT_TRUNCATION_ENABLED_ENV, raising=False)
        else:
            monkeypatch.setenv(HEARTH_NB_PAGE_CONTEXT_TRUNCATION_ENABLED_ENV, flag)

        url = "https://example.com/report"
        prompt = f"Summarize {url}"
        body = "The garden grows yellow roses. " + body_tail
        monkeypatch.setattr(web, "fetch_https_page_result", AsyncMock(return_value=HttpsFetchResult(True, body)))
        tool = ApprovalGatedTool(web.ResearchWebPageTool(), gate=Mock(), chat_id="test")
        state = TurnIntegrityState(user_text=prompt)
        if prefetch:
            result = await url_prefetch_user_message(
                prompt, tool_profile="all", web_research_enabled=True, integrity_state=state,
                research_tool=tool, num_ctx=num_ctx,
            )
            assert result is not None
            assert ("Hearth read only the beginning" in result.model_user_text) is shortened
        else:
            tokens = bind_fetch_turn_context(user_query=prompt, num_ctx=num_ctx)
            try:
                result = await tool.execute(url=url)
            finally:
                reset_fetch_turn_context(tokens)
            hook = HearthIntegrityHook(ToolRegistry(), state)
            await hook.after_execute_tool(None, SimpleNamespace(name=tool.name), tool, {"url": url}, result)

        record, = state.tool_results
        plain = page_plaintext_from_tool_payload(record.content)
        assert plain.startswith("The garden grows yellow roses.")
        if shortened:
            assert len(plain) <= page_fetch_char_budget(num_ctx)
            assert "Tail sentinel." not in plain
        else:
            assert plain.endswith(body_tail.strip())
        assert record.page_truncated is shortened
        reply = finalize_turn_reply(
            prompt, "The garden grows yellow roses.", tool_results=state.tool_results,
        )
        assert (PAGE_READ_NOTE in reply) is shortened

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("reply", "append_notice"),
    [
        ("The report discusses the team's context budget.", True),
        ("The report discusses a cut-off date.", True),
        ("The page was not truncated.", True),
        ("The page was truncated?", True),
        ("The page was truncated.", False),
        ("I could only read part of the page.", False),
        ("The rest of the page was omitted.", False),
        ("The page was cut off.", False),
    ],
)
def test_page_read_notice_requires_an_actual_disclosure(reply, append_notice):
    from hearth_nb.web_citations import PAGE_READ_NOTE, ensure_web_sources_cited

    def cited(text):
        return ensure_web_sources_cited(text, sources=[], research_tool_error=False, page_truncated=True)

    finalized = cited(reply)
    assert (PAGE_READ_NOTE in finalized) is append_notice
    assert cited(finalized) == finalized


@pytest.mark.parametrize("research_tool_error", [False, True], ids=["success-only", "mixed-results"])
def test_successful_truncated_read_discloses_when_summary_says_could_not_find(research_tool_error):
    from hearth_nb.web_citations import PAGE_READ_NOTE, ensure_web_sources_cited

    summary = 'The report says the committee "could not find funding".'
    url = "https://example.com/report"
    reply = ensure_web_sources_cited(
        summary, sources=[url], research_tool_error=research_tool_error, page_truncated=True,
    )

    assert reply == f"{summary}\n\n{PAGE_READ_NOTE}\n\nSources:\n- example.com ({url})"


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
