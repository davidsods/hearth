"""search_web / research_web_page network helpers (HEA-161; MIT ddgs via existing lock).

Eval installs optional transport hooks so hermetic fixtures reach these functions
without this module importing hearth_daemon. Production leaves the hooks unset.
"""

from __future__ import annotations

import asyncio
import codecs
import contextvars
import ipaddress
import logging
import random
import socket
import threading
import time
from collections.abc import Coroutine, Iterable
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, TypeVar
from urllib.parse import urljoin

import httpcore
import httpx

from hearth_nb.egress_hosts import SEARCH_WEB_DDGS_BACKENDS
from hearth_nb.egress_hosts import host_from_https_url, normalize_egress_host
from hearth_nb.egress_logger import append_egress_record
from hearth_nb.egress_policy import log_tool_redirect
from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.egress_proxy_resolve import ip_literal_forbidden
from hearth_nb.flags import is_flag_enabled
from hearth_nb.query_expansion import expand_search_query
from hearth_nb.research_fixture import (
    fixture_page_text,
    fixture_search_urls,
    research_fixture_active,
)

_SearchHook = Callable[..., Awaitable[str | None]]
_FetchHook = Callable[..., Awaitable["HttpsFetchResult | str | None"]]
_WebResult = TypeVar("_WebResult")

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
    truncated: bool = False

_EVAL_SEARCH: contextvars.ContextVar[_SearchHook | None] = contextvars.ContextVar(
    "hearth_nb_eval_search", default=None
)
_EVAL_FETCH: contextvars.ContextVar[_FetchHook | None] = contextvars.ContextVar(
    "hearth_nb_eval_fetch", default=None
)
WEB_STEP_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "hearth_nb_web_step_deadline", default=None
)
_WEB_EGRESS_CANCELLED: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "hearth_nb_web_egress_cancelled", default=None
)


def web_step_timeout(default: float = float("inf")) -> float:
    """Cap a network operation by the research step's remaining wall time."""
    cancelled = _WEB_EGRESS_CANCELLED.get()
    if cancelled is not None and cancelled.is_set():
        return 0.0
    deadline = WEB_STEP_DEADLINE.get()
    if deadline is None:
        return default
    return min(default, deadline - time.monotonic())


async def run_with_web_egress(
    tool: str, hosts: Iterable[str], run: Callable[[], Coroutine[Any, Any, _WebResult]]
) -> _WebResult:
    """Open and close the possibly blocking egress scope on a worker."""
    from hearth_nb.egress_policy import user_egress_tool

    span = user_egress_tool(tool, declared_hosts=hosts)
    cancel_event = threading.Event()
    context = contextvars.copy_context()
    context.run(_WEB_EGRESS_CANCELLED.set, cancel_event)
    lock = threading.Lock()
    opened = closing = False

    def enter_span() -> None:
        if web_step_timeout() <= 0:
            raise asyncio.TimeoutError
        span.__enter__()

    def open_span() -> None:
        nonlocal opened
        context.run(enter_span)
        with lock:
            if not closing:
                opened = True
                return
        # DNS finished after cancellation. Close even if the event loop has stopped.
        context.run(span.__exit__, None, None, None)

    loop = asyncio.get_running_loop()
    cancelled = False
    try:
        await loop.run_in_executor(None, open_span)
        if web_step_timeout() <= 0:
            raise asyncio.TimeoutError
        return await asyncio.create_task(run(), context=context.copy())
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        cancel_event.set()
        with lock:
            closing = True
            close_here = opened
        if close_here:
            # The scope's ContextVar tokens belong to the context used to open it.
            close = loop.run_in_executor(None, context.run, span.__exit__, None, None, None)
            if not cancelled:
                await asyncio.shield(close)


def web_step_httpx_hooks(default: float) -> dict[str, list[Callable[..., None]]]:
    if WEB_STEP_DEADLINE.get() is None and _WEB_EGRESS_CANCELLED.get() is None:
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
        return _ddgs_rotation(query, max_results=max_results, proxy=None) or _ddg_html_fallback(
            query, max_results=max_results, proxy=None
        )
    from hearth_nb.egress_hosts import SEARCH_WEB_DDGS_BACKEND_HOSTS
    from hearth_nb.search_tunnel import SearchTunnel

    hosts = {h for names in SEARCH_WEB_DDGS_BACKEND_HOSTS.values() for h in names}
    with SearchTunnel(hosts) as tunnel:
        return _ddgs_rotation(query, max_results=max_results, proxy=tunnel.url) or _ddg_html_fallback(
            query, max_results=max_results, proxy=tunnel.url
        )


_DDG_HTML_URL = "https://html.duckduckgo.com/html/"
_DDG_HTML_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.0 Safari/605.1.15"
    ),
    "Accept": "text/html",
}


def _ddg_html_result_urls(html: str, max_results: int) -> list[str]:
    """Result links from the DuckDuckGo HTML page (``result__a`` anchors, ``uddg`` redirect unwrapped)."""
    import re
    from urllib.parse import parse_qs, unquote, urlparse

    urls: list[str] = []
    for tag in re.findall(r"<a\b[^>]*\bresult__a\b[^>]*>", html or ""):
        match = re.search(r'href="([^"]+)"', tag)
        if not match:
            continue
        href = match.group(1).replace("&amp;", "&")
        if href.startswith("//"):
            href = "https:" + href
        parsed = urlparse(href)
        if parsed.hostname and parsed.hostname.endswith("duckduckgo.com"):
            target = parse_qs(parsed.query).get("uddg", [""])[0]
            if not target:
                continue  # ad (y.js) or other internal link
            href = unquote(target)
            parsed = urlparse(href)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            continue
        if href not in urls:
            urls.append(href)
        if len(urls) >= max_results:
            break
    return urls


def _ddg_html_fallback(query: str, *, max_results: int, proxy: str | None) -> list[str]:
    """Last resort when every ddgs backend came back empty: one plain GET to a declared host.

    ddgs POSTs to the same host and gets a 202 challenge from some networks while a GET with a
    browser User-Agent still returns results (measured live on lane 6, Dec 23).
    """
    timeout = web_step_timeout(8)
    if timeout <= 0:
        return []
    try:
        with httpx.Client(
            proxy=proxy, timeout=timeout, headers=_DDG_HTML_HEADERS, follow_redirects=False
        ) as client:
            response = client.get(_DDG_HTML_URL, params={"q": query})
    except Exception:  # noqa: BLE001 - fallback only; the caller reports the failure
        return []
    if (
        is_flag_enabled("HEARTH_NB_OUTBOUND_REQUEST_LOG_ENABLED")
        and is_flag_enabled("HEARTH_NB_SEARCH_HISTORY_ENABLED")
    ):
        try:
            append_egress_record({
                "kind": "tool",
                "phase": "request",
                "host": normalize_egress_host(response.url.host),
                "reason": "search_web_duckduckgo_html",
            })
        except OSError:
            logging.getLogger(__name__).warning("Could not write DuckDuckGo search history.")
    if response.status_code != 200:
        return []
    return _ddg_html_result_urls(response.text, max_results)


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
_MAX_PAGE_HOPS = 8
_PAGE_TIMEOUT = 8.0
# Whole read, across redirects and body streaming; _PAGE_TIMEOUT only bounds inactivity.
_PAGE_WALL_SECONDS = 20.0
# Worst-case UTF-8 width, so a page cap of max_bytes characters can still fill.
_PAGE_BYTES_PER_CHAR = 4


def _public_page_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_global and not ip_literal_forbidden(address)


def public_page_host_allowed(host: str) -> bool:
    """Reject local names and non-public literals before opening a page scope."""
    host = normalize_egress_host(host)
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".localdomain")):
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # The OS resolver also accepts legacy IPv4 spellings.
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return True
    return _public_page_address(address)


def _public_page_peers(url: httpx.URL) -> list[str]:
    host = url.raw_host.decode("ascii")
    if url.scheme not in {"http", "https"} or not host or not public_page_host_allowed(host):
        raise httpx.ConnectError("Page host is not public")
    try:
        answers = socket.getaddrinfo(host, url.port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise httpx.ConnectError("Page host could not be resolved") from exc
    addresses = [
        ipaddress.ip_address(sockaddr[0])
        for family, _, _, _, sockaddr in answers
        if family in {socket.AF_INET, socket.AF_INET6}
    ]
    if not addresses or any(not _public_page_address(address) for address in addresses):
        raise httpx.ConnectError("Page host did not resolve exclusively to public addresses")
    return list(dict.fromkeys(str(address) for address in addresses))


class _PublicPageTransport(httpx.HTTPTransport):
    def handle_request(self, request: httpx.Request) -> httpx.Response:
        peers = _public_page_peers(request.url)
        for peer in peers:
            timeout = web_step_timeout(_PAGE_TIMEOUT)
            if timeout <= 0:
                raise httpx.TimeoutException("research web step expired")
            # Keep the logical URL on the client for cookies and redirects. Connect
            # to the vetted IP while preserving the HTTP Host and the TLS identity.
            pinned = httpx.Request(
                request.method,
                request.url.copy_with(host=peer),
                headers=request.headers,
                stream=request.stream,
                extensions={
                    **request.extensions,
                    "sni_hostname": request.url.raw_host.decode("ascii"),
                    "timeout": httpx.Timeout(timeout).as_dict(),
                },
            )
            try:
                return super().handle_request(pinned)
            except httpx.ConnectError:
                if peer == peers[-1]:
                    raise
        raise httpx.ConnectError("Page host could not be reached")


def _socket_timeout(timeout: float | None) -> float | None:
    remaining = web_step_timeout()
    if remaining <= 0:
        raise httpcore.ReadTimeout("research web step expired")
    if remaining == float("inf"):
        return timeout
    return remaining if timeout is None else min(timeout, remaining)


class _DeadlineNetworkStream(httpcore.NetworkStream):
    """Re-check the deadline on every socket operation, header bytes included."""

    def __init__(self, stream: httpcore.NetworkStream) -> None:
        self._stream = stream

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._stream.read(max_bytes, _socket_timeout(timeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._stream.write(buffer, _socket_timeout(timeout))

    def close(self) -> None:
        self._stream.close()

    def start_tls(self, ssl_context: Any, server_hostname: str | None = None, timeout: float | None = None):
        try:
            timeout = _socket_timeout(timeout)
        except httpcore.TimeoutException:
            self._stream.close()  # httpcore does not own this socket yet.
            raise
        return _DeadlineNetworkStream(self._stream.start_tls(ssl_context, server_hostname, timeout))

    def get_extra_info(self, info: str) -> Any:
        return self._stream.get_extra_info(info)


class _DeadlineNetworkBackend(httpcore.SyncBackend):
    def connect_tcp(self, host: str, port: int, timeout: float | None = None, local_address=None, socket_options=None):
        stream = super().connect_tcp(host, port, _socket_timeout(timeout), local_address, socket_options)
        return _DeadlineNetworkStream(stream)


def _with_deadline_sockets(transport: httpx.HTTPTransport) -> httpx.HTTPTransport:
    # httpx==0.28.1 has no public network_backend option; fail closed if that changes.
    pool = getattr(transport, "_pool", None)
    if not hasattr(pool, "_network_backend"):
        raise httpx.TransportError("page transport cannot enforce the read deadline")
    pool._network_backend = _DeadlineNetworkBackend()
    return transport


def _url_origin(url: str) -> tuple[str, str, int | None]:
    parsed = httpx.URL(url)
    scheme = parsed.scheme.lower()
    host = parsed.raw_host.decode("ascii").lower()
    default_port = 443 if scheme == "https" else 80 if scheme == "http" else None
    port = parsed.port if parsed.port is not None else default_port
    return (scheme, host, port)


def _fetch_page_hops(url: str, *, max_bytes: int) -> HttpsFetchResult:
    from hearth_nb.egress_enforce import active_proxy_span_id
    from hearth_nb.egress_proxy_client import permit_ipc_configured
    from hearth_nb.egress_proxy_client import request_redirect_host
    from hearth_nb.http_egress import httpx_client_extra_kwargs

    client_options = httpx_client_extra_kwargs()
    if (proxy := client_options.pop("proxy", None)) is None:
        transport = _PublicPageTransport(
            trust_env=False,
            # Two different TLS hostnames can resolve to the same IP.
            limits=httpx.Limits(max_keepalive_connections=0),
        )
    else:
        transport = httpx.HTTPTransport(proxy=proxy, trust_env=False)
    client_options["transport"] = _with_deadline_sockets(transport)
    initial_host = host_from_https_url(url)
    if not initial_host or not public_page_host_allowed(initial_host):
        return HttpsFetchResult(ok=False)
    log_requests = is_flag_enabled("HEARTH_NB_OUTBOUND_REQUEST_LOG_ENABLED")
    current = url
    with httpx.Client(
        follow_redirects=False,
        timeout=_PAGE_TIMEOUT,
        headers=_research_page_request_headers(),
        event_hooks=web_step_httpx_hooks(_PAGE_TIMEOUT),
        **client_options,
    ) as client:
        for _hop in range(_MAX_PAGE_HOPS):
            if web_step_timeout() <= 0:
                return HttpsFetchResult(ok=False)
            # Identity keeps the byte cap meaningful; compressed bodies could expand per chunk.
            with client.stream("GET", current, headers={"Accept-Encoding": "identity"}) as response:
                if log_requests:
                    # Tool metadata rows are ignored by the socket audit summary.
                    append_egress_record({
                        "kind": "tool",
                        "phase": "request",
                        "host": normalize_egress_host(response.url.host),
                        "reason": "fetch_web_page",
                        "request_body_bytes": 0,
                    })
                if response.status_code not in _REDIRECT_STATUS_CODES:
                    response.raise_for_status()
                    if response.headers.get("content-encoding", "identity").strip().lower() not in {"", "identity"}:
                        return HttpsFetchResult(ok=False)
                    text, truncated = _read_page_text(response, max_bytes)
                    return HttpsFetchResult(
                        ok=True, text=text or "(empty page)", final_url=str(response.url), truncated=truncated,
                    )
            # Closed before any blocking redirect bookkeeping; status and headers stay readable.
            if response.status_code in _REDIRECT_STATUS_CODES:
                if web_step_timeout() <= 0:
                    return HttpsFetchResult(ok=False)
                location = response.headers.get("location")
                if not location:
                    return HttpsFetchResult(ok=False, status_code=response.status_code)
                from_host = host_from_https_url(current)
                next_url = urljoin(current, location)
                to_host = host_from_https_url(next_url)
                if not to_host or not public_page_host_allowed(to_host):
                    return HttpsFetchResult(ok=False, status_code=response.status_code)
                if from_host:
                    log_tool_redirect("research_web_page", from_host, to_host)
                elif permit_ipc_configured():
                    if not request_redirect_host(active_proxy_span_id(), to_host):
                        return HttpsFetchResult(ok=False)
                if _url_origin(current) != _url_origin(next_url):
                    if (cookies := getattr(client, "cookies", None)) is not None:
                        cookies.clear()
                current = next_url
                continue
    return HttpsFetchResult(ok=False)


def _read_page_text(response: httpx.Response, max_chars: int) -> tuple[str, bool]:
    """Return capped decoded text and whether the reader omitted any of the body."""
    cap = max(0, max_chars) * _PAGE_BYTES_PER_CHAR
    decoder = codecs.getincrementaldecoder(response.encoding or "utf-8")(errors="replace")
    parts: list[str] = []
    chars = read = 0
    try:
        for raw_chunk in response.iter_bytes():
            # At an exact cap, the next non-empty chunk distinguishes truncation from EOF.
            if chars >= max_chars or read >= cap:
                return "".join(parts)[:max_chars], True
            chunk = raw_chunk[: cap - read]
            read += len(chunk)
            parts.append(decoder.decode(chunk))
            chars += len(parts[-1])
            if chars > max_chars or len(chunk) < len(raw_chunk):
                return "".join(parts)[:max_chars], True
    except (httpx.ReadTimeout, httpx.ReadError):
        if chars < max_chars and read < cap:
            raise
        return "".join(parts)[:max_chars], True
    parts.append(decoder.decode(b"", final=True))
    text = "".join(parts)
    return text[:max_chars], len(text) > max_chars


def fetch_https_page_sync_result(url: str, *, max_bytes: int = 32_000) -> HttpsFetchResult:
    if research_fixture_active():
        text = fixture_page_text(url)
        if text is None:
            return HttpsFetchResult(ok=False)
        return HttpsFetchResult(ok=True, text=text[:max_bytes], final_url=url, truncated=len(text) > max_bytes)
    try:
        if web_step_timeout() <= 0:
            return HttpsFetchResult(ok=False)
        deadline = time.monotonic() + _PAGE_WALL_SECONDS
        outer = WEB_STEP_DEADLINE.get()
        token = WEB_STEP_DEADLINE.set(deadline if outer is None else min(outer, deadline))
        try:
            return _fetch_page_hops(url, max_bytes=max_bytes)
        finally:
            WEB_STEP_DEADLINE.reset(token)
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code if exc.response is not None else None
        return HttpsFetchResult(ok=False, status_code=code)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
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
        return HttpsFetchResult(ok=True, text=text[:limit], final_url=url, truncated=len(text) > limit)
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
