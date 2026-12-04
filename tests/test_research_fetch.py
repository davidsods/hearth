"""Web research allowlist and search fallback."""

from __future__ import annotations

import httpx
import pytest

from hearth_daemon.research_url_policy import (
    normalize_research_url,
    research_url_allowed,
    urls_from_user_text,
)
from hearth_daemon.tools.research_fetch import (
    fetch_deterministic_user_url_plaintext,
    fetch_research_page_with_fallback,
)


def test_user_url_allowed_without_search() -> None:
    text = "Fetch https://example.com/page please"
    assert urls_from_user_text(text)
    assert research_url_allowed(
        "https://example.com/page",
        user_text=text,
        allowed_urls=set(),
    )


def test_guessed_url_not_allowed_without_search() -> None:
    assert not research_url_allowed(
        "https://invented.example.fake/page",
        user_text="look up Paris weather on the web",
        allowed_urls=set(),
    )


@pytest.mark.asyncio
async def test_404_triggers_search_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    import hearth_daemon.tools.web_research as web_research_mod
    import hearth_daemon.tools.web_search as web_search_mod

    async def fake_search(_q: str, *, max_results: int = 5, client=None) -> list[str]:
        return [normalize_research_url("https://example.com/ok")]

    async def fake_fetch(url: str, *, max_bytes: int = 512_000, client=None, timeout=15.0) -> str:
        if url.endswith("/bad"):
            req = httpx.Request("GET", url)
            resp = httpx.Response(404, request=req)
            raise httpx.HTTPStatusError("missing", request=req, response=resp)
        return "Paris capital"

    monkeypatch.setattr(web_search_mod, "search_web_urls", fake_search)
    monkeypatch.setattr(web_research_mod, "fetch_page_text", fake_fetch)

    allowed = {normalize_research_url("https://example.com/bad")}
    _url, body, _allowed = await fetch_research_page_with_fallback(
        "https://example.com/bad",
        user_text="look up capital of France on the web",
        allowed_urls=allowed,
        max_bytes=50_000,
    )

    assert "Paris capital" in body
    assert body.startswith("Content from")


@pytest.mark.asyncio
async def test_user_provided_url_404_does_not_search_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hearth_daemon.tools.research_fetch as research_fetch_mod

    async def fake_search(_q: str, *, max_results: int = 5, client=None) -> list[str]:
        raise AssertionError("search fallback must not run for explicit user URL")

    async def fake_fetch(url: str, *, max_bytes: int = 512_000, client=None, timeout=15.0) -> str:
        req = httpx.Request("GET", url)
        resp = httpx.Response(404, request=req)
        raise httpx.HTTPStatusError("missing", request=req, response=resp)

    import hearth_daemon.tools.web_research as web_research_mod
    import hearth_daemon.tools.web_search as web_search_mod

    monkeypatch.setattr(web_search_mod, "search_web_urls", fake_search)
    monkeypatch.setattr(web_research_mod, "fetch_page_text", fake_fetch)

    user_text = "Please fetch https://hearth-eval-dead.example/nope and summarize."
    allowed = {normalize_research_url("https://hearth-eval-dead.example/nope")}
    _url, body, _allowed = await fetch_research_page_with_fallback(
        "https://hearth-eval-dead.example/nope",
        user_text=user_text,
        allowed_urls=allowed,
        max_bytes=50_000,
    )
    assert body.startswith("TOOL_ERROR")
    assert "404" in body


@pytest.mark.asyncio
async def test_search_only_turn_fetches_user_url_deterministically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hearth_daemon.tools.web_research as web_research_mod

    async def fake_fetch(url: str, *, max_bytes: int = 512_000, client=None, timeout=15.0) -> str:
        if "hearth-eval-fixture" in url:
            return "The capital of France is Paris."
        raise AssertionError(f"unexpected fetch {url}")

    monkeypatch.setattr(web_research_mod, "fetch_page_text", fake_fetch)

    user_text = (
        "Fetch https://hearth-eval-fixture.example/doc and tell me the capital of France."
    )
    plain, err, _allowed = await fetch_deterministic_user_url_plaintext(
        user_text,
        tools_invoked=["search_web"],
        allowed_urls=urls_from_user_text(user_text),
        max_bytes=50_000,
    )
    assert not err
    assert "paris" in plain.lower()