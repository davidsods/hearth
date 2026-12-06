"""HEA-200: structured research_web_page fetch status and per-URL failure tracking."""

from __future__ import annotations

import asyncio

import pytest

from hearth_nb.action_verify import ToolResultRecord, classify_tool_result
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.web_content_sanitize import adopt_research_page_for_tool
from hearth_nb.web_search_runtime import HttpsFetchResult, RESEARCH_FETCH_FAILED_MESSAGE
from hearth_nb.web_turn_context import web_turn_context_from_tool_results


def test_research_tool_dead_url_fixed_error_no_wrap(monkeypatch: pytest.MonkeyPatch) -> None:
    import hearth_nb.tools.web as web_mod
    from hearth_nb.tools.web import ResearchWebPageTool

    url = "https://dead.example/nope"

    async def dead_fetch(requested: str) -> HttpsFetchResult:
        assert requested == url
        return HttpsFetchResult(ok=False, status_code=404)

    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    monkeypatch.setattr(web_mod, "fetch_https_page_result", dead_fetch)
    body = asyncio.run(ResearchWebPageTool().execute(url))
    text = str(body)
    assert text.strip() == RESEARCH_FETCH_FAILED_MESSAGE
    assert "HEARTH_UNTRUSTED_PAGE_START" not in text
    rec = classify_tool_result("research_web_page", text, research_url=url)
    assert rec.status == "error"


def test_research_tool_http_502_classified_error_no_phrase_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hearth_nb.tools.web as web_mod
    from hearth_nb.tools.web import ResearchWebPageTool

    url = "https://gateway.example/bad"

    async def bad_gateway(requested: str) -> HttpsFetchResult:
        assert requested == url
        return HttpsFetchResult(ok=False, status_code=502)

    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    monkeypatch.setattr(web_mod, "fetch_https_page_result", bad_gateway)
    text = str(asyncio.run(ResearchWebPageTool().execute(url)))
    assert text.strip() == RESEARCH_FETCH_FAILED_MESSAGE
    rec = classify_tool_result("research_web_page", text, research_url=url)
    assert rec.status == "error"
    assert "http 502" not in text.lower()


def test_user_url_ok_followup_404_keeps_answer_and_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED", raising=False)
    good = "https://good.example/page"
    dead = "https://dead.example/nope"
    page = adopt_research_page_for_tool(good, "Good page summary about widgets.")
    user = f"Fetch {good} and also check {dead}."
    records = [
        ToolResultRecord(
            "research_web_page",
            page,
            "ok",
            research_url=good,
        ),
        ToolResultRecord(
            "research_web_page",
            RESEARCH_FETCH_FAILED_MESSAGE,
            "error",
            cause="tool_error",
            research_url=dead,
        ),
    ]
    model = "Widgets are described on the good page."
    out = finalize_turn_reply(user, model, tool_results=records)
    lower = out.lower()
    assert "widget" in lower
    assert dead.lower() in lower
    assert "couldn't load" in lower
    assert "sources:" in lower
    assert good in out


def test_user_url_retry_after_failure_clears_failed_state() -> None:
    url = "https://retry.example/doc"
    page = adopt_research_page_for_tool(url, "Retry succeeded with useful facts.")
    records = [
        ToolResultRecord(
            "research_web_page",
            RESEARCH_FETCH_FAILED_MESSAGE,
            "error",
            research_url=url,
        ),
        ToolResultRecord("research_web_page", page, "ok", research_url=url),
    ]
    user = f"Please fetch {url} and summarize."
    ctx = web_turn_context_from_tool_results(records, user_text=user)
    assert ctx.user_fetch_failed_urls == ()
    assert ctx.research_tool_error is False
    assert "useful facts" in ctx.research_fetched_plaintext.lower()


def test_two_user_urls_one_dead_notice_names_only_dead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED", raising=False)
    good = "https://good.example/a"
    dead = "https://dead.example/b"
    page = adopt_research_page_for_tool(good, "Alpha project release notes.")
    records = [
        ToolResultRecord("research_web_page", page, "ok", research_url=good),
        ToolResultRecord(
            "research_web_page",
            RESEARCH_FETCH_FAILED_MESSAGE,
            "error",
            research_url=dead,
        ),
    ]
    user = f"Read {good} and {dead}."
    model = "Alpha project shipped this week."
    out = finalize_turn_reply(user, model, tool_results=records)
    lower = out.lower()
    assert "couldn't load" in lower
    assert dead in out
    assert f"couldn't load {good.lower()}" not in lower
    assert "sources:" in lower
    assert good in out