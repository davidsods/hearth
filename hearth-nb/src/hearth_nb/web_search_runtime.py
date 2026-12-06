"""search_web / research_web_page network helpers (HEA-161; MIT ddgs via existing lock).

Eval installs optional transport hooks so hermetic fixtures reach these functions
without this module importing hearth_daemon. Production leaves the hooks unset.
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass
from typing import Awaitable, Callable

from urllib.parse import urljoin

import httpx

from hearth_nb.egress_hosts import host_from_https_url
from hearth_nb.egress_policy import log_tool_redirect
from hearth_nb.egress_policy import to_thread_with_context

_SearchHook = Callable[..., Awaitable[str | None]]
_FetchHook = Callable[..., Awaitable["HttpsFetchResult | str | None"]]

RESEARCH_FETCH_FAILED_MESSAGE = (
    "TOOL_ERROR: Could not fetch the page. "
    "Tell the user you could not load the page. Do not invent content."
)


@dataclass(frozen=True)
class HttpsFetchResult:
    ok: bool
    text: str = ""
    status_code: int | None = None

_EVAL_SEARCH: contextvars.ContextVar[_SearchHook | None] = contextvars.ContextVar(
    "hearth_nb_eval_search", default=None
)
_EVAL_FETCH: contextvars.ContextVar[_FetchHook | None] = contextvars.ContextVar(
    "hearth_nb_eval_fetch", default=None
)


def install_eval_web_transport(
    search: _SearchHook | None = None,
    fetch: _FetchHook | None = None,
) -> None:
    """Install one-turn search/fetch overrides. None keeps the network path."""
    _EVAL_SEARCH.set(search)
    _EVAL_FETCH.set(fetch)


def clear_eval_web_transport() -> None:
    install_eval_web_transport(None, None)


def eval_fetch_hook() -> _FetchHook | None:
    return _EVAL_FETCH.get()


def search_web_sync(query: str, *, max_results: int = 5) -> str:
    """Sync ddgs text search (primp client inside ddgs; runs on worker thread)."""
    from ddgs import DDGS

    q = (query or "").strip()
    if not q:
        return "TOOL_ERROR: empty search query"
    rows = DDGS(timeout=5).text(q, max_results=max_results, backend="auto") or []
    lines: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        href = str(row.get("href") or "").strip()
        if href:
            lines.append(href)
    if not lines:
        return "Search returned no URLs."
    return "Search results:\n" + "\n".join(lines[:max_results])


async def search_web(query: str, *, max_results: int = 5) -> str:
    hook = _EVAL_SEARCH.get()
    if hook is not None:
        overridden = await hook(query, max_results=max_results)
        if overridden is not None:
            return overridden
    return await to_thread_with_context(search_web_sync, query, max_results=max_results)


def _record_research_redirects(response: httpx.Response) -> None:
    for prior in response.history:
        location = prior.headers.get("location")
        if not location:
            continue
        from_host = host_from_https_url(str(prior.url))
        to_host = host_from_https_url(urljoin(str(prior.url), location))
        if from_host and to_host:
            log_tool_redirect("research_web_page", from_host, to_host)


def fetch_https_page_sync_result(url: str, *, max_bytes: int = 32_000) -> HttpsFetchResult:
    try:
        response = httpx.get(url, follow_redirects=True, timeout=8.0)
        _record_research_redirects(response)
        response.raise_for_status()
        text = response.text
        if len(text) > max_bytes:
            text = text[:max_bytes]
        return HttpsFetchResult(ok=True, text=text or "(empty page)")
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code if exc.response is not None else None
        return HttpsFetchResult(ok=False, status_code=code)
    except httpx.HTTPError:
        return HttpsFetchResult(ok=False)


def fetch_https_page_sync(url: str, *, max_bytes: int = 32_000) -> str:
    result = fetch_https_page_sync_result(url, max_bytes=max_bytes)
    if not result.ok:
        return RESEARCH_FETCH_FAILED_MESSAGE
    return result.text


async def fetch_https_page_result(url: str) -> HttpsFetchResult:
    hook = _EVAL_FETCH.get()
    if hook is not None:
        overridden = await hook(url)
        if overridden is not None:
            if isinstance(overridden, HttpsFetchResult):
                return overridden
            return HttpsFetchResult(ok=True, text=overridden)
    return await to_thread_with_context(fetch_https_page_sync_result, url)


async def fetch_https_page(url: str) -> str:
    result = await fetch_https_page_result(url)
    if not result.ok:
        return RESEARCH_FETCH_FAILED_MESSAGE
    return result.text