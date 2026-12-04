"""search_web excerpts (PIP-54): small models need page text, not just URLs."""

from __future__ import annotations

import asyncio

import pytest

from hearth_daemon.tools import search_excerpts
from hearth_daemon.tools import web_research as web_research_mod


def test_relevant_excerpt_prefers_query_lines() -> None:
    page = "Home\nTickets\nShop\nFinal score: Chicago Bears 27, Detroit Lions 24\nCookie policy\n"
    out = search_excerpts.relevant_excerpt(page, "bears game score", max_chars=200)
    assert "Bears 27" in out
    assert "Cookie" not in out


def test_relevant_excerpt_respects_budget() -> None:
    page = "\n".join(f"bears line {i} " + "x" * 80 for i in range(50))
    out = search_excerpts.relevant_excerpt(page, "bears", max_chars=300)
    assert 0 < len(out) <= 300


def test_fetch_search_excerpts_skips_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_fetch(url: str, max_bytes: int = 0, **_: object) -> str:
        if "bad" in url:
            raise RuntimeError("boom")
        return f"Bears news from {url}\nBears won 27-24"

    monkeypatch.setattr(web_research_mod, "fetch_page_text", fake_fetch)
    urls = ["https://bad.example/a", "https://good.example/b", "https://good.example/c"]
    out = asyncio.run(search_excerpts.fetch_search_excerpts(urls, "bears score", max_pages=2))
    assert [u for u, _ in out] == ["https://good.example/b", "https://good.example/c"]
    assert all("27-24" in text for _, text in out)


def test_excerpts_ground_search_requires_key_terms() -> None:
    assert not search_excerpts.excerpts_ground_search(
        "weather San Francisco tomorrow",
        [("https://en.wikipedia.org/wiki/San", "San means saint in Spanish.")],
    )
    assert not search_excerpts.excerpts_ground_search(
        "F1 race recent",
        [("https://www.merriam-webster.com/dictionary/most", "most — adjective, greatest.")],
    )
    assert search_excerpts.excerpts_ground_search(
        "F1 race recent",
        [("https://www.formula1.com/", "Max Verstappen won the latest F1 race.")],
    )
    assert not search_excerpts.excerpts_ground_search(
        "latest news NASA",
        [("https://www.foxnews.com/", "Breaking news headlines from around the world.")],
    )
    assert search_excerpts.excerpts_ground_search(
        "latest news NASA",
        [("https://www.nasa.gov/news/", "NASA announced the Artemis II launch window.")],
    )
