"""search_web / research_web_page network helpers (HEA-161; MIT ddgs via existing lock).

Eval installs optional transport hooks so hermetic fixtures reach these functions
without this module importing hearth_daemon. Production leaves the hooks unset.
"""

from __future__ import annotations

import contextvars
import random
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

from urllib.parse import urljoin

import httpx

from hearth_nb.egress_hosts import SEARCH_WEB_DDGS_BACKENDS
from hearth_nb.egress_hosts import host_from_https_url
from hearth_nb.egress_policy import log_tool_redirect
from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.query_expansion import expand_search_query
from hearth_nb.research_fixture import (
    fixture_page_text,
    fixture_search_urls,
    research_fixture_active,
)

_SearchHook = Callable[..., Awaitable[str | None]]
_FetchHook = Callable[..., Awaitable["HttpsFetchResult | str | None"]]

HEARTH_HTTP_USER_AGENT = (
    "Hearth/0.1 (local assistant; +https://github.com/davidsods/hearth) httpx"
)

RESEARCH_FETCH_FAILED_MESSAGE = (
    "TOOL_ERROR: Could not fetch the page. "
    "Tell the user you could not load the page. Do not invent content."
)


def page_fetch_failed_tool_message(url: str = "") -> str:
    """Model-facing copy when a page fetch failed (research_web_page or browser_open)."""
    label = (url or "").strip() or "the page"
    return (
        f"TOOL_ERROR: Could not fetch {label}. "
        "Tell the user you could not load the page — it may be dead or unreachable — "
        "and you have no summary to share. Do not invent content."
    )


def is_page_fetch_failure_tool_message(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return False
    if stripped == RESEARCH_FETCH_FAILED_MESSAGE:
        return True
    return stripped.lower().startswith("tool_error: could not fetch ")


@dataclass(frozen=True)
class HttpsFetchResult:
    ok: bool
    text: str = ""
    status_code: int | None = None
    final_url: str = ""

_EVAL_SEARCH: contextvars.ContextVar[_SearchHook | None] = contextvars.ContextVar(
    "hearth_nb_eval_search", default=None
)
_EVAL_FETCH: contextvars.ContextVar[_FetchHook | None] = contextvars.ContextVar(
    "hearth_nb_eval_fetch", default=None
)
WEB_STEP_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "hearth_nb_web_step_deadline", default=None
)


def web_step_timeout(default: float = float("inf")) -> float:
    """Cap a network operation by the research step's remaining wall time."""
    deadline = WEB_STEP_DEADLINE.get()
    if deadline is None:
        return default
    return min(default, deadline - time.monotonic())


def web_step_httpx_hooks(default: float) -> dict[str, list[Callable[..., None]]]:
    if WEB_STEP_DEADLINE.get() is None:
        return {}

    def remaining() -> float:
        timeout = web_step_timeout(default)
        if timeout <= 0:
            raise httpx.TimeoutException("research web step expired")
        return timeout

    def cap_request(request: httpx.Request) -> None:
        # Redirect requests inherit the previous hop's timeouts.
        request.extensions["timeout"] = httpx.Timeout(remaining()).as_dict()

    class DeadlineStream(httpx.SyncByteStream):
        def __init__(self, stream: httpx.SyncByteStream):
            self.stream = stream

        def __iter__(self):
            for chunk in self.stream:
                remaining()
                yield chunk

        def close(self) -> None:
            self.stream.close()

    def cap_body(response: httpx.Response) -> None:
        # A read timeout alone only limits the wait for the next chunk.
        response.stream = DeadlineStream(response.stream)

    return {"request": [cap_request], "response": [cap_body]}

# Explicit ddgs backends only; hosts must stay in SEARCH_WEB_DDGS_BACKEND_HOSTS.
_SEARCH_BACKENDS = SEARCH_WEB_DDGS_BACKENDS
_MAX_WALL_SECONDS = 20.0
_MAX_RETRIES_PER_BACKEND = 2
_COOLDOWN_SECONDS = 60.0
_INITIAL_BACKOFF_SECONDS = 0.5
_MAX_BACKOFF_SECONDS = 4.0
_BACKEND_COOLDOWNS: dict[str, float] = {}
_SESSION_BLOCKED_BACKENDS: set[str] = set()
_sleep: Callable[[float], None] = time.sleep
_uniform: Callable[[float, float], float] = random.uniform


def _backoff_delay(attempt: int) -> float:
    """Exponential backoff with jitter for rate limits and transient errors."""
    capped = min(_INITIAL_BACKOFF_SECONDS * (2**attempt), _MAX_BACKOFF_SECONDS)
    return capped * _uniform(0.5, 1.5)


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


def ddgs_rotation_backends(configured: tuple[str, ...] | None = None) -> tuple[str, ...]:
    """Configured backends that exist and are enabled in the installed ddgs (never ``auto``)."""
    from ddgs.engines import ENGINES

    enabled = ENGINES.get("text", {})
    names = configured if configured is not None else _SEARCH_BACKENDS
    return tuple(name for name in names if name in enabled)


def _free_engine_search_sync(query: str, *, max_results: int) -> list[str]:
    """No-account DDGS rotation; sockets close before the call returns (HEA-172)."""
    from hearth_nb.http_egress import egress_http_proxy_url

    if egress_http_proxy_url() is not None:
        # OS-sandbox mode keeps its existing path; the egress proxy owns upstream sockets.
        return _ddgs_rotation(query, max_results=max_results, proxy=None)
    from hearth_nb.egress_hosts import SEARCH_WEB_DDGS_BACKEND_HOSTS
    from hearth_nb.search_tunnel import SearchTunnel

    hosts = {h for names in SEARCH_WEB_DDGS_BACKEND_HOSTS.values() for h in names}
    with SearchTunnel(hosts) as tunnel:
        return _ddgs_rotation(query, max_results=max_results, proxy=tunnel.url)


def _ddgs_rotation(query: str, *, max_results: int, proxy: str | None) -> list[str]:
    """DDGS rotation with bounded wall time and per-backend retry."""
    from ddgs import DDGS

    deadline = time.monotonic() + _MAX_WALL_SECONDS
    step_deadline = WEB_STEP_DEADLINE.get()
    if step_deadline is not None:
        deadline = min(deadline, step_deadline)
    for backend in ddgs_rotation_backends():
        if time.monotonic() >= deadline:
            break
        if (
            backend in _SESSION_BLOCKED_BACKENDS
            or _BACKEND_COOLDOWNS.get(backend, 0) > time.monotonic()
        ):
            continue
        for attempt in range(_MAX_RETRIES_PER_BACKEND):
            timeout = web_step_timeout(5)
            if timeout <= 0 or time.monotonic() >= deadline:
                break
            try:
                # DDGS/primp have no close(); the SearchTunnel above closes the sockets.
                with DDGS(timeout=timeout, proxy=proxy) as client:
                    rows = client.text(query, max_results=max_results, backend=backend) or []
            except Exception as exc:  # DDGS exposes backend HTTP status only in some failures.
                status = _http_status(exc)
                if status == 403:
                    _SESSION_BLOCKED_BACKENDS.add(backend)
                elif status == 429:
                    _BACKEND_COOLDOWNS[backend] = time.monotonic() + _COOLDOWN_SECONDS
                retryable = status in {429, None}
                if retryable and attempt + 1 < _MAX_RETRIES_PER_BACKEND:
                    remaining = deadline - time.monotonic()
                    delay = min(_backoff_delay(attempt), remaining)
                    if delay > 0:
                        _sleep(delay)
                    continue
                break
            if lines := _result_urls(rows, max_results):
                return lines
            break
    return []


SEARCH_ALL_BACKENDS_FAILED_MESSAGE = (
    "TOOL_ERROR: web search failed across all available backends"
)


def search_web_sync(query: str, *, max_results: int = 5) -> str:
    """Sync search: optional Tavily slot, then no-account engines."""
    from hearth_nb.tavily_search import tavily_enabled, tavily_search_urls

    if research_fixture_active():
        urls = fixture_search_urls(query)[: max(0, max_results)]
        if urls:
            return "Search results:\n" + "\n".join(urls)
        return "Search returned no URLs."
    q = (query or "").strip()
    if not q:
        return "TOOL_ERROR: empty search query"
    if web_step_timeout() <= 0:
        return SEARCH_ALL_BACKENDS_FAILED_MESSAGE
    if tavily_enabled():
        urls, _reason = tavily_search_urls(q, max_results=max_results)
        if urls:
            return "Search results:\n" + "\n".join(urls)
    if web_step_timeout() <= 0:
        return SEARCH_ALL_BACKENDS_FAILED_MESSAGE
    lines = _free_engine_search_sync(q, max_results=max_results)
    if lines:
        return "Search results:\n" + "\n".join(lines)
    return SEARCH_ALL_BACKENDS_FAILED_MESSAGE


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


async def search_web(query: str, *, max_results: int = 5) -> str:
    query = expand_search_query(query)
    if research_fixture_active():
        urls = fixture_search_urls(query)[: max(0, max_results)]
        if urls:
            return "Search results:\n" + "\n".join(urls)
        return "Search returned no URLs."
    hook = _EVAL_SEARCH.get()
    if hook is not None:
        overridden = await hook(query, max_results=max_results)
        if overridden is not None:
            return overridden
    return await to_thread_with_context(search_web_sync, query, max_results=max_results)


def _research_page_request_headers() -> dict[str, str]:
    return {"User-Agent": HEARTH_HTTP_USER_AGENT}


_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_MAX_HTTPS_PROXY_REDIRECT_HOPS = 8


def _record_research_redirects(response: httpx.Response) -> None:
    for prior in response.history:
        location = prior.headers.get("location")
        if not location:
            continue
        from_host = host_from_https_url(str(prior.url))
        to_host = host_from_https_url(urljoin(str(prior.url), location))
        if from_host and to_host:
            log_tool_redirect("research_web_page", from_host, to_host)


def _egress_proxy_fetch_enabled() -> bool:
    from hearth_nb.http_egress import egress_http_proxy_url

    return egress_http_proxy_url() is not None


def _fetch_https_page_legacy(url: str, *, max_bytes: int) -> HttpsFetchResult:
    if WEB_STEP_DEADLINE.get() is None:
        response = httpx.get(
            url,
            follow_redirects=True,
            timeout=8.0,
            headers=_research_page_request_headers(),
        )
    else:
        with httpx.Client(
            follow_redirects=True,
            headers=_research_page_request_headers(),
            event_hooks=web_step_httpx_hooks(8.0),
        ) as client:
            response = client.get(url)
    _record_research_redirects(response)
    response.raise_for_status()
    text = response.text
    if len(text) > max_bytes:
        text = text[:max_bytes]
    return HttpsFetchResult(ok=True, text=text or "(empty page)", final_url=str(response.url))


def _fetch_https_page_proxy_hops(url: str, *, max_bytes: int) -> HttpsFetchResult:
    from hearth_nb.egress_enforce import active_proxy_span_id
    from hearth_nb.egress_proxy_client import permit_ipc_configured
    from hearth_nb.egress_proxy_client import request_redirect_host
    from hearth_nb.http_egress import httpx_client_extra_kwargs

    current = url
    with httpx.Client(
        follow_redirects=False,
        timeout=8.0,
        headers=_research_page_request_headers(),
        event_hooks=web_step_httpx_hooks(8.0),
        **httpx_client_extra_kwargs(),
    ) as client:
        for _hop in range(_MAX_HTTPS_PROXY_REDIRECT_HOPS):
            response = client.get(current)
            if response.status_code in _REDIRECT_STATUS_CODES:
                if web_step_timeout() <= 0:
                    return HttpsFetchResult(ok=False)
                location = response.headers.get("location")
                if not location:
                    return HttpsFetchResult(ok=False, status_code=response.status_code)
                from_host = host_from_https_url(current)
                next_url = urljoin(current, location)
                to_host = host_from_https_url(next_url)
                if not to_host:
                    return HttpsFetchResult(ok=False, status_code=response.status_code)
                if from_host:
                    log_tool_redirect("research_web_page", from_host, to_host)
                elif permit_ipc_configured():
                    if not request_redirect_host(active_proxy_span_id(), to_host):
                        return HttpsFetchResult(ok=False)
                current = next_url
                continue
            response.raise_for_status()
            text = response.text
            if len(text) > max_bytes:
                text = text[:max_bytes]
            return HttpsFetchResult(ok=True, text=text or "(empty page)", final_url=current)
    return HttpsFetchResult(ok=False)


def fetch_https_page_sync_result(url: str, *, max_bytes: int = 32_000) -> HttpsFetchResult:
    if research_fixture_active():
        text = fixture_page_text(url)
        if text is None:
            return HttpsFetchResult(ok=False)
        return HttpsFetchResult(ok=True, text=text[:max_bytes], final_url=url)
    try:
        if web_step_timeout() <= 0:
            return HttpsFetchResult(ok=False)
        if _egress_proxy_fetch_enabled():
            return _fetch_https_page_proxy_hops(url, max_bytes=max_bytes)
        return _fetch_https_page_legacy(url, max_bytes=max_bytes)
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


async def fetch_https_page_result(url: str, *, max_bytes: int | None = None) -> HttpsFetchResult:
    if research_fixture_active():
        text = fixture_page_text(url)
        if text is None:
            return HttpsFetchResult(ok=False)
        limit = 32_000 if max_bytes is None else max_bytes
        return HttpsFetchResult(ok=True, text=text[:limit], final_url=url)
    hook = _EVAL_FETCH.get()
    if hook is not None:
        overridden = await hook(url)
        if overridden is not None:
            if isinstance(overridden, HttpsFetchResult):
                return overridden
            return HttpsFetchResult(ok=True, text=overridden)
    limit = {} if max_bytes is None else {"max_bytes": max_bytes}
    return await to_thread_with_context(fetch_https_page_sync_result, url, **limit)


async def fetch_https_page(url: str) -> str:
    result = await fetch_https_page_result(url)
    if not result.ok:
        return RESEARCH_FETCH_FAILED_MESSAGE
    return result.text
