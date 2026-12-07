"""search_web / research_web_page network helpers (HEA-161; MIT ddgs via existing lock).

Eval installs optional transport hooks so hermetic fixtures reach these functions
without this module importing hearth_daemon. Production leaves the hooks unset.
"""

from __future__ import annotations

import contextvars
import os
import subprocess
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

from urllib.parse import urljoin

import httpx

from hearth_nb.egress_hosts import host_from_https_url
from hearth_nb.egress_policy import log_tool_redirect
from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.query_expansion import expand_search_query

_SearchHook = Callable[..., Awaitable[str | None]]
_FetchHook = Callable[..., Awaitable["HttpsFetchResult | str | None"]]

HEARTH_HTTP_USER_AGENT = (
    "Hearth/0.1 (local assistant; +https://github.com/davidsods/hearth) httpx"
)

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

# Do not pass a disabled DDGS backend: DDGS then silently falls back to "auto".
_SEARCH_BACKENDS = ("yahoo", "startpage", "duckduckgo", "brave", "mojeek")
_SUPPLEMENT_BACKENDS = ("wikipedia", "grokipedia")
_COOLDOWN_SECONDS = 60.0
_INITIAL_BACKOFF_SECONDS = 0.5
_MAX_BACKOFF_SECONDS = 2.0
_BACKEND_COOLDOWNS: dict[str, float] = {}
_SESSION_BLOCKED_BACKENDS: set[str] = set()
_sleep: Callable[[float], None] = time.sleep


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
    """Sync no-account search with one context-managed DDGS client per attempt."""
    from ddgs import DDGS

    q = (query or "").strip()
    if not q:
        return "TOOL_ERROR: empty search query"
    backoff_total = 0.0
    rate_limit_count = 0
    for backend in (*_SEARCH_BACKENDS, *_SUPPLEMENT_BACKENDS):
        if (
            backend in _SESSION_BLOCKED_BACKENDS
            or _BACKEND_COOLDOWNS.get(backend, 0) > time.monotonic()
        ):
            continue
        try:
            # DDGS has no close() (its primp client does not expose one); __exit__ is
            # still mandatory so future DDGS releases cannot outlive this tool span.
            with DDGS(timeout=5) as client:
                rows = client.text(q, max_results=max_results, backend=backend) or []
        except Exception as exc:  # DDGS exposes backend HTTP status only in some failures.
            status = _http_status(exc)
            if status == 403:
                _SESSION_BLOCKED_BACKENDS.add(backend)
            elif status == 429:
                _BACKEND_COOLDOWNS[backend] = time.monotonic() + _COOLDOWN_SECONDS
                delay = min(
                    _INITIAL_BACKOFF_SECONDS * 2**rate_limit_count,
                    _MAX_BACKOFF_SECONDS - backoff_total,
                )
                if delay > 0:
                    _sleep(delay)
                    backoff_total += delay
                rate_limit_count += 1
            continue
        if lines := _result_urls(rows, max_results):
            return "Search results:\n" + "\n".join(lines)
    if lines := _tavily_urls(q, max_results):
        return "Search results:\n" + "\n".join(lines)
    return "TOOL_ERROR: web search failed across all available backends"


def _result_urls(rows: object, max_results: int) -> list[str]:
    if not isinstance(rows, list):
        return []
    urls: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if href := str(row.get("href") or row.get("url") or "").strip():
            urls.append(href)
    return urls[:max_results]


def _http_status(exc: Exception) -> int | None:
    text = str(exc)
    for status in (403, 429):
        if str(status) in text:
            return status
    return None


def _tavily_key() -> str | None:
    if key := os.environ.get("HEARTH_TAVILY_API_KEY", "").strip():
        return key
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", "hearth-tavily", "-w"],
            capture_output=True,
            check=False,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode == 0 and (key := result.stdout.strip()):
        return key
    return None


def _tavily_urls(query: str, max_results: int) -> list[str]:
    """Use Tavily only after DDGS failed, and never probe it without a key."""
    key = _tavily_key()
    if not key:
        return []
    try:
        response = httpx.post(
            "https://api.tavily.com/search",
            json={"api_key": key, "query": query, "max_results": max_results},
            timeout=5.0,
        )
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        return []
    rows = payload.get("results") if isinstance(payload, dict) else None
    return _result_urls(rows, max_results)


async def search_web(query: str, *, max_results: int = 5) -> str:
    query = expand_search_query(query)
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


def _research_page_request_headers() -> dict[str, str]:
    return {"User-Agent": HEARTH_HTTP_USER_AGENT}


def fetch_https_page_sync_result(url: str, *, max_bytes: int = 32_000) -> HttpsFetchResult:
    try:
        response = httpx.get(
            url,
            follow_redirects=True,
            timeout=8.0,
            headers=_research_page_request_headers(),
        )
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