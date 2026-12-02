"""Lightweight web search (DuckDuckGo HTML) to discover real URLs."""

from __future__ import annotations

import logging
import re
from html.parser import HTMLParser
from urllib.parse import quote_plus

import httpx

from hearth_daemon.research_url_policy import normalize_research_url
from hearth_daemon.tools.web_research import USER_AGENT, WebResearchError

logger = logging.getLogger(__name__)

_DDG_HTML = "https://html.duckduckgo.com/html/"


class _ResultLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._in_result_link = False
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag != "a":
            return
        attrs_dict = dict(attrs)  # type: ignore[arg-type]
        cls = attrs_dict.get("class", "")
        if "result__a" in cls:
            href = attrs_dict.get("href", "")
            if href.startswith("http"):
                self._in_result_link = True
                try:
                    self.urls.append(normalize_research_url(href))
                except ValueError:
                    pass

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._in_result_link = False


async def search_web_urls(
    query: str,
    *,
    max_results: int = 5,
    client: httpx.AsyncClient | None = None,
) -> list[str]:
    q = (query or "").strip()
    if not q:
        raise WebResearchError("Search query must not be empty.")
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=15.0,
            headers={"User-Agent": USER_AGENT},
        )
    try:
        resp = await client.post(
            _DDG_HTML,
            data={"q": q},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        resp.raise_for_status()
        parser = _ResultLinkParser()
        parser.feed(resp.text)
        urls: list[str] = []
        seen: set[str] = set()
        for url in parser.urls:
            if url in seen:
                continue
            seen.add(url)
            urls.append(url)
            if len(urls) >= max_results:
                break
        if not urls:
            # Fallback: extract http(s) links from page (rare DDG layout change).
            for match in re.finditer(r'href="(https?://[^"]+)"', resp.text):
                try:
                    url = normalize_research_url(match.group(1))
                except ValueError:
                    continue
                if url in seen or "duckduckgo.com" in url:
                    continue
                seen.add(url)
                urls.append(url)
                if len(urls) >= max_results:
                    break
        return urls
    finally:
        if owns_client:
            await client.aclose()