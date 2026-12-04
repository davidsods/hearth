"""DuckDuckGo HTML search retry and multi-backend fallback."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from hearth_daemon.tools.web_research import WebResearchError
from hearth_daemon.tools.web_search import search_web_urls
from hearth_daemon.tools.web_search_turn import run_web_search

from hearth_daemon.agent import AgentDeps
from hearth_daemon.approvals import ApprovalGate
from hearth_daemon.memory import MemoryStore
from hearth_daemon.skills.registry import SkillRegistry

_DDG_HTML = "https://html.duckduckgo.com/html/"
_DDG_LITE = "https://lite.duckduckgo.com/lite/"
_BING = "https://www.bing.com/search"
_BRAVE = "https://search.brave.com/search"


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
async def test_connect_timeout_on_first_backend_falls_through() -> None:
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if _BING in str(request.url):
            raise httpx.ConnectTimeout("")
        if _BRAVE in str(request.url):
            html = (
                '<a class="result-header" href="https://example.net/ok">Result</a>'
            )
            return httpx.Response(200, text=html)
        return httpx.Response(200, text="<html></html>")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        urls = await search_web_urls("timeout fallback", client=client)
    assert _BING in calls[0]
    assert any("example.net" in u for u in urls)


@pytest.mark.asyncio
async def test_run_web_search_connect_timeout_then_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hearth_daemon.tools.search_excerpts as excerpts_mod
    import hearth_daemon.tools.web_search as web_search_mod

    live = web_search_mod.search_web_urls

    async def handler(request: httpx.Request) -> httpx.Response:
        if _BING in str(request.url):
            raise httpx.ConnectTimeout("")
        if _BRAVE in str(request.url):
            html = (
                '<a class="result-header" href="https://scores.example/bears">Bears</a>'
            )
            return httpx.Response(200, text=html)
        return httpx.Response(200, text="<html></html>")

    transport = httpx.MockTransport(handler)

    async def search_with_mock_client(query: str, *, max_results: int = 5, client=None) -> list[str]:
        _ = client
        async with httpx.AsyncClient(transport=transport) as mock_client:
            return await live(query, max_results=max_results, client=mock_client)

    async def fake_excerpts(urls, query, *, max_bytes=0):
        _ = query, max_bytes
        return [(urls[0], "Final: Bears 27-24")]

    monkeypatch.setattr(web_search_mod, "search_web_urls", search_with_mock_client)
    monkeypatch.setattr(excerpts_mod, "fetch_search_excerpts", fake_excerpts)

    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    deps = AgentDeps(
        memory=memory,
        approvals=approvals,
        skills=SkillRegistry(memory, tmp_path / "skills"),
        chat_id="1",
        user_turn_text="bears score",
        tools_invoked=[],
    )
    result = await run_web_search(deps, "bears score")
    memory.close()
    assert "scores.example" in result
    assert not deps.research_tool_error


@pytest.mark.asyncio
async def test_run_web_search_all_backends_timeout_returns_tool_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hearth_daemon.tools.web_search as web_search_mod

    live = web_search_mod.search_web_urls

    async def handler(request: httpx.Request) -> httpx.Response:
        _ = request
        raise httpx.ConnectTimeout("")

    transport = httpx.MockTransport(handler)

    async def search_with_mock_client(query: str, *, max_results: int = 5, client=None) -> list[str]:
        _ = client
        async with httpx.AsyncClient(transport=transport) as mock_client:
            return await live(query, max_results=max_results, client=mock_client)

    monkeypatch.setattr(web_search_mod, "search_web_urls", search_with_mock_client)

    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    deps = AgentDeps(
        memory=memory,
        approvals=approvals,
        skills=SkillRegistry(memory, tmp_path / "skills"),
        chat_id="1",
        user_turn_text="weather",
        tools_invoked=[],
    )
    result = await run_web_search(deps, "Chicago weather")
    memory.close()
    assert result.startswith("TOOL_ERROR: Web search failed")
    assert deps.research_tool_error is True


@pytest.mark.asyncio
async def test_all_backends_connect_timeout_raises_without_propagating_transport() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        _ = request
        raise httpx.ConnectTimeout("")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(WebResearchError, match="ConnectTimeout") as exc:
            await search_web_urls("query", client=client)
    msg = str(exc.value)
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