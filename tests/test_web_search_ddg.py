"""DuckDuckGo HTML search retry and multi-backend fallback."""

from __future__ import annotations

import httpx
import pytest

from hearth_daemon.tools.web_research import WebResearchError
from hearth_daemon.tools.web_search import search_web_urls

_DDG_HTML = "https://html.duckduckgo.com/html/"
_DDG_LITE = "https://lite.duckduckgo.com/lite/"


@pytest.mark.asyncio
async def test_ddg_202_retries_then_parses_results() -> None:
    calls = {"n": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if _DDG_HTML in str(request.url) and calls["n"] < 3:
            return httpx.Response(202, text="accepted")
        html = (
            '<a class="result__a" href="https://example.com/austen">Jane Austen</a>'
        )
        return httpx.Response(200, text=html)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        urls = await search_web_urls("Pride and Prejudice author", client=client)
    assert calls["n"] >= 3
    assert any("example.com" in u for u in urls)


@pytest.mark.asyncio
async def test_ddg_persistent_202_falls_back_to_lite() -> None:
    calls = {"n": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        url = str(request.url)
        if _DDG_HTML in url:
            return httpx.Response(202, text="accepted")
        if _DDG_LITE in url:
            html = (
                '<a class="result-link" href="https://example.org/ok">OK</a>'
            )
            return httpx.Response(200, text=html)
        return httpx.Response(404, text="missing")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        urls = await search_web_urls("fallback query", client=client)
    assert any("example.org" in u for u in urls)


@pytest.mark.asyncio
async def test_all_backends_fail_lists_each_outcome() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body>no results here</body></html>")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(WebResearchError, match="0 parsed results") as exc:
            await search_web_urls("query", client=client)
    msg = str(exc.value)
    assert "_search_duckduckgo_html" in msg
    assert "_search_bing_html" in msg


@pytest.mark.asyncio
async def test_all_backends_fail_raises_clear_error() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(202, text="accepted")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(
            WebResearchError,
            match=r"failed after|time budget|no results|Web search HTTP|Web search failed",
        ):
            await search_web_urls("query", client=client)