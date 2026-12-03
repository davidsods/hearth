"""DuckDuckGo HTML search retry behavior."""

from __future__ import annotations

import httpx
import pytest

from hearth_daemon.tools.web_research import WebResearchError
from hearth_daemon.tools.web_search import search_web_urls


@pytest.mark.asyncio
async def test_ddg_202_retries_then_parses_results() -> None:
    calls = {"n": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(202, text="accepted")
        html = (
            '<a class="result__a" href="https://example.com/austen">Jane Austen</a>'
        )
        return httpx.Response(200, text=html)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        urls = await search_web_urls("Pride and Prejudice author", client=client)
    assert calls["n"] == 3
    assert any("example.com" in u for u in urls)


@pytest.mark.asyncio
async def test_ddg_exhausted_retries_raises_clear_error() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(202, text="accepted")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(WebResearchError, match="failed after"):
            await search_web_urls("query", client=client)