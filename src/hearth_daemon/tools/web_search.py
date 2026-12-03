"""Lightweight web search (HTML scrapers, no API keys) to discover real URLs."""

from __future__ import annotations

import asyncio
import base64
import html as html_module
import logging
import re
import time
from html.parser import HTMLParser
from typing import Awaitable, Callable
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from hearth_daemon.research_url_policy import normalize_research_url
from hearth_daemon.tools.web_research import USER_AGENT, WebResearchError

logger = logging.getLogger(__name__)

_SEARCH_BUDGET_SEC = 6.0
_DDG_HTML = "https://html.duckduckgo.com/html/"
_DDG_LITE = "https://lite.duckduckgo.com/lite/"
_BRAVE_HTML = "https://search.brave.com/search"
_BING_HTML = "https://www.bing.com/search"
_DDG_RETRYABLE_STATUS = frozenset({202, 429, 502, 503})


class _ResultLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag != "a":
            return
        attrs_dict = dict(attrs)  # type: ignore[arg-type]
        cls = attrs_dict.get("class", "")
        if "result__a" in cls:
            href = attrs_dict.get("href", "")
            if href.startswith("http"):
                try:
                    self.urls.append(normalize_research_url(href))
                except ValueError:
                    pass


def _collect_unique_urls(
    candidates: list[str],
    *,
    max_results: int,
    seen: set[str],
    skip_hosts: frozenset[str] = frozenset(),
) -> list[str]:
    out: list[str] = []
    for href in candidates:
        if href in seen:
            continue
        if any(host in href for host in skip_hosts):
            continue
        try:
            url = normalize_research_url(href)
        except ValueError:
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append(url)
        if len(out) >= max_results:
            break
    return out


def _href_links(html: str, *, class_hint: str | None = None) -> list[str]:
    flags = re.IGNORECASE | re.DOTALL
    if class_hint:
        pattern = (
            rf'<a[^>]+class="[^"]*{re.escape(class_hint)}[^"]*"[^>]+href="([^"]+)"'
        )
    else:
        pattern = r'href="([^"]+)"'
    return [html_module.unescape(h) for h in re.findall(pattern, html, flags=flags)]


def _decode_duckduckgo_redirect(href: str) -> str | None:
    href = href.strip()
    if not href:
        return None
    if href.startswith("//"):
        href = f"https:{href}"
    parsed = urlparse(href)
    query = parse_qs(parsed.query)
    if "uddg" in query and query["uddg"]:
        return unquote(query["uddg"][0])
    match = re.search(r"[?&]uddg=([^&\"]+)", href, flags=re.IGNORECASE)
    if match:
        return unquote(match.group(1))
    return None


def _decode_bing_ck_redirect(href: str) -> str | None:
    href = html_module.unescape(href)
    match = re.search(r"[?&]u=(a1[a-zA-Z0-9_-]+)", href)
    if not match:
        return None
    encoded = match.group(1)[2:]
    pad = "=" * (-len(encoded) % 4)
    try:
        return base64.urlsafe_b64decode(encoded + pad).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


def _resolve_result_href(href: str, *, skip_hosts: frozenset[str]) -> str | None:
    href = href.strip()
    if not href or href.startswith("javascript:"):
        return None
    if "duckduckgo.com/l/" in href or "uddg=" in href:
        decoded = _decode_duckduckgo_redirect(href)
        if decoded:
            href = decoded
    elif "bing.com/ck/a" in href:
        decoded = _decode_bing_ck_redirect(href)
        if decoded:
            href = decoded
    if href.startswith("//"):
        href = f"https:{href}"
    if not href.startswith("http"):
        return None
    if any(host in href for host in skip_hosts):
        return None
    try:
        return normalize_research_url(href)
    except ValueError:
        return None


def parse_bing_result_urls(html: str, *, max_results: int) -> list[str]:
    skip = frozenset({"bing.com", "microsoft.com"})
    links: list[str] = []
    for block in re.finditer(
        r'<li class="b_algo"[^>]*>(.*?)</li>',
        html,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        for match in re.finditer(
            r'<h2>\s*<a[^>]+href="([^"]+)"',
            block.group(1),
            flags=re.IGNORECASE,
        ):
            links.append(html_module.unescape(match.group(1)))
            break
    if not links:
        for match in re.finditer(
            r'href="(https://www\.bing\.com/ck/a[^"]+)"',
            html,
            flags=re.IGNORECASE,
        ):
            links.append(html_module.unescape(match.group(1)))
    out: list[str] = []
    seen: set[str] = set()
    for href in links:
        resolved = _resolve_result_href(href, skip_hosts=skip)
        if not resolved or resolved in seen:
            continue
        seen.add(resolved)
        out.append(resolved)
        if len(out) >= max_results:
            break
    return out


def parse_duckduckgo_lite_urls(html: str, *, max_results: int) -> list[str]:
    skip = frozenset({"duckduckgo.com"})
    candidates = _href_links(html, class_hint="result-link") or _href_links(html)
    out: list[str] = []
    seen: set[str] = set()
    for href in candidates:
        resolved = _resolve_result_href(href, skip_hosts=skip)
        if not resolved or resolved in seen:
            continue
        seen.add(resolved)
        out.append(resolved)
        if len(out) >= max_results:
            break
    return out


async def _post_with_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    data: dict[str, str],
    deadline: float,
    max_attempts: int,
    backoff_sec: tuple[float, ...],
) -> httpx.Response:
    resp: httpx.Response | None = None
    for attempt in range(max_attempts):
        if time.monotonic() >= deadline:
            break
        resp = await client.post(
            url,
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if resp.status_code in _DDG_RETRYABLE_STATUS:
            wait = backoff_sec[min(attempt, len(backoff_sec) - 1)]
            logger.warning(
                "Web search HTTP %s from %s; retry %s/%s in %.1fs",
                resp.status_code,
                urlparse(url).netloc,
                attempt + 1,
                max_attempts,
                wait,
            )
            await asyncio.sleep(wait)
            continue
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise WebResearchError(
                f"Web search HTTP {exc.response.status_code} from {urlparse(url).netloc}."
            ) from exc
        return resp
    code = resp.status_code if resp is not None else "unknown"
    raise WebResearchError(
        f"Web search failed after {max_attempts} attempts (last HTTP {code})."
    )


async def _get_with_status(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str],
    deadline: float,
) -> httpx.Response:
    if time.monotonic() >= deadline:
        raise WebResearchError("Web search time budget exhausted.")
    resp = await client.get(url, params=params)
    if resp.status_code in _DDG_RETRYABLE_STATUS:
        raise WebResearchError(f"Web search HTTP {resp.status_code} from {urlparse(url).netloc}.")
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise WebResearchError(
            f"Web search HTTP {exc.response.status_code} from {urlparse(url).netloc}."
        ) from exc
    return resp


async def _search_duckduckgo_html(
    client: httpx.AsyncClient,
    query: str,
    *,
    max_results: int,
    seen: set[str],
    deadline: float,
) -> list[str]:
    resp = await _post_with_retry(
        client,
        _DDG_HTML,
        data={"q": query},
        deadline=deadline,
        max_attempts=2,
        backoff_sec=(0.35, 0.75),
    )
    parser = _ResultLinkParser()
    parser.feed(resp.text)
    urls = _collect_unique_urls(
        parser.urls,
        max_results=max_results,
        seen=seen,
        skip_hosts=frozenset({"duckduckgo.com"}),
    )
    if not urls:
        urls = _collect_unique_urls(
            _href_links(resp.text),
            max_results=max_results,
            seen=seen,
            skip_hosts=frozenset({"duckduckgo.com"}),
        )
    return urls


async def _search_duckduckgo_lite(
    client: httpx.AsyncClient,
    query: str,
    *,
    max_results: int,
    seen: set[str],
    deadline: float,
) -> list[str]:
    resp = await _get_with_status(
        client,
        _DDG_LITE,
        params={"q": query},
        deadline=deadline,
    )
    urls = parse_duckduckgo_lite_urls(resp.text, max_results=max_results)
    out: list[str] = []
    for url in urls:
        if url in seen:
            continue
        seen.add(url)
        out.append(url)
        if len(out) >= max_results:
            break
    return out


async def _search_brave_html(
    client: httpx.AsyncClient,
    query: str,
    *,
    max_results: int,
    seen: set[str],
    deadline: float,
) -> list[str]:
    resp = await _get_with_status(
        client,
        _BRAVE_HTML,
        params={"q": query, "source": "web"},
        deadline=deadline,
    )
    links = _href_links(resp.text, class_hint="result-header")
    if not links:
        links = [
            m.group(1)
            for m in re.finditer(
                r'data-url="(https?://[^"]+)"',
                resp.text,
                flags=re.IGNORECASE,
            )
        ]
    return _collect_unique_urls(
        links,
        max_results=max_results,
        seen=seen,
        skip_hosts=frozenset({"search.brave.com", "brave.com"}),
    )


async def _search_bing_html(
    client: httpx.AsyncClient,
    query: str,
    *,
    max_results: int,
    seen: set[str],
    deadline: float,
) -> list[str]:
    resp = await _get_with_status(
        client,
        _BING_HTML,
        params={"q": query},
        deadline=deadline,
    )
    urls = parse_bing_result_urls(resp.text, max_results=max_results)
    out: list[str] = []
    for url in urls:
        if url in seen:
            continue
        seen.add(url)
        out.append(url)
        if len(out) >= max_results:
            break
    return out


_Backend = Callable[
    [httpx.AsyncClient, str],
    Awaitable[list[str]],
]


async def _run_backend(
    backend: _Backend,
    client: httpx.AsyncClient,
    query: str,
    *,
    max_results: int,
    seen: set[str],
    deadline: float,
) -> list[str]:
    return await backend(client, query, max_results=max_results, seen=seen, deadline=deadline)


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
            timeout=httpx.Timeout(8.0, connect=3.0),
            headers={"User-Agent": USER_AGENT},
        )
    deadline = time.monotonic() + _SEARCH_BUDGET_SEC
    # Bing tends to be most reliable; DDG HTML often 202/403 or connect timeouts.
    backends: tuple[_Backend, ...] = (
        _search_bing_html,
        _search_brave_html,
        _search_duckduckgo_html,
        _search_duckduckgo_lite,
    )
    outcomes: list[str] = []
    seen: set[str] = set()
    try:
        for backend in backends:
            if time.monotonic() >= deadline:
                outcomes.append(f"{backend.__name__}: time budget exhausted")
                break
            try:
                urls = await _run_backend(
                    backend,
                    client,
                    q,
                    max_results=max_results,
                    seen=seen,
                    deadline=deadline,
                )
            except (WebResearchError, httpx.HTTPError, httpx.TimeoutException, OSError) as exc:
                outcomes.append(f"{backend.__name__}: {type(exc).__name__}: {exc!r}")
                logger.warning(
                    "Web search backend %s failed query=%r: %s",
                    backend.__name__,
                    q,
                    repr(exc),
                )
                continue
            if urls:
                return urls[:max_results]
            outcomes.append(f"{backend.__name__}: 0 parsed results")
        if outcomes:
            raise WebResearchError(
                "Web search failed (" + "; ".join(outcomes) + ")."
            )
        raise WebResearchError("Web search returned no results.")
    finally:
        if owns_client:
            await client.aclose()