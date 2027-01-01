"""Hermetic browser fixtures for shared eval cases (HEA-227)."""

from __future__ import annotations

import os
import socket
import threading
from collections.abc import Mapping
from contextlib import ExitStack
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlsplit, urlunsplit

from hearth_nb.browser.backend import (
    BrowserPageState,
    FakeBrowserBackend,
    PlaywrightBrowserBackend,
    reset_browser_backend_for_tests,
    set_browser_backend_for_tests,
)
from hearth_nb.browser.scope import BrowserHostScope
from hearth_nb.web_search_runtime import page_fetch_failed_tool_message

from hearth_nb_dev.eval.browser_route_fixture import (
    BrowserActionRouteFixture,
    BrowserFormRouteFixture,
    BrowserRouteFixture,
)

_LOCAL: _LocalHttpFixture | None = None
_REPLAY: tuple[BrowserActionRouteFixture, Mapping[str, Any]] | None = None


class _TransientFailureBrowserFixture(FakeBrowserBackend):
    def __init__(self, fixtures: dict[str, str], fail_once: list[str]) -> None:
        super().__init__(fixtures=fixtures)
        self._fail_once = set(fail_once)

    async def open_url(self, url: str, *, tool: str, scope: BrowserHostScope) -> BrowserPageState | str:
        if url in self._fail_once:
            self._fail_once.remove(url)
            return page_fetch_failed_tool_message(url)
        return await super().open_url(url, tool=tool, scope=scope)


class _LocalHttpFixture:
    def __init__(self, httpd: ThreadingHTTPServer, requests: list[tuple[str, str]], stopping: threading.Event) -> None:
        self.base_url = f"http://127.0.0.1:{httpd.server_port}"
        self._httpd = httpd
        self._stopping = stopping
        self.requests = requests
        self.benchmark: _BenchmarkBrowser | None = None
        self.transport_stubs = ExitStack()

    def shutdown(self) -> None:
        self.transport_stubs.close()
        self._stopping.set()
        self._httpd.shutdown()
        self._httpd.server_close()


def _start_local_server(
    pages: Mapping[str, str], responses: Mapping[str, Mapping[str, Any]] | None = None,
) -> _LocalHttpFixture:
    """Serve pages. ``responses`` can give a path a status, a redirect location, a delay, or never answer it."""
    special = {str(path).lstrip("/"): spec for path, spec in (responses or {}).items()}
    stopping = threading.Event()
    bodies = {str(path).lstrip("/"): str(html) for path, html in pages.items()}
    requests: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def parse_request(self) -> bool:
            if not super().parse_request():
                return False
            requests.append((self.command, urlsplit(self.path).path))
            return True

        def log_message(self, format: str, *args: object) -> None:  # noqa: A003
            del format, args

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0].lstrip("/")
            body = bodies.get(path, "").encode("utf-8")
            spec = special.get(path, {})
            if spec.get("hang"):
                stopping.wait()
                return
            if spec.get("delay_seconds") and stopping.wait(float(spec["delay_seconds"])):
                return
            self.send_response(int(spec.get("status", 200 if path in bodies else 404)))
            if location := spec.get("location"):
                self.send_header("Location", str(location))
            self.send_header("Content-Type", spec.get("content_type", "text/html; charset=utf-8"))
            if csp := spec.get("csp"):
                self.send_header("Content-Security-Policy", csp)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            self.send_response(403)
            self.end_headers()

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return _LocalHttpFixture(httpd, requests, stopping)


class _BenchmarkBrowser(PlaywrightBrowserBackend):
    """Observe the real DOM at teardown and keep the benchmark on its fixture origin."""

    def __init__(self, base_url: str, expected: Mapping[str, Any]) -> None:
        super().__init__()
        self.origin = urlsplit(base_url)[:2]
        self.expected = expected
        self.controls_match = False
        self.outside_fixture = False

    async def open_url(self, url: str, *, tool: str, scope: BrowserHostScope) -> BrowserPageState | str:
        parsed = urlsplit(url)
        if parsed[:2] != self.origin:
            self.outside_fixture = True
            return page_fetch_failed_tool_message(url)
        if "synthetic_origin" not in self.expected:
            return await super().open_url(url, tool=tool, scope=scope)

        from hearth_nb.web_search_runtime import _EVAL_FETCH, HttpsFetchResult

        async def unavailable(target: str) -> HttpsFetchResult:
            return HttpsFetchResult(ok=False, text="", status_code=None, final_url=target)

        token = _EVAL_FETCH.set(unavailable)
        try:
            return await super().open_url(url, tool=tool, scope=scope)
        finally:
            _EVAL_FETCH.reset(token)

    async def close(self) -> None:
        controls = self.expected.get("controls", {})
        try:
            if controls and self._page and urlsplit(self._page.url).path == self.expected["draft_path"]:
                self.controls_match = await self._page.evaluate(
                    """controls => Object.entries(controls).every(([id, expected]) => {
                        const el = document.getElementById(id);
                        return el && (typeof expected === 'boolean' ? el.checked : el.value) === expected;
                    })""",
                    controls,
                )
        finally:
            await super().close()


def _stub_benchmark_transport(local: _LocalHttpFixture, base_url: str, *, private: bool) -> None:
    """Run real Chromium and route policy against synthetic origins and a loopback transport."""
    from playwright.async_api import BrowserType, Route

    assert local.benchmark is not None
    benchmark = local.benchmark
    original_fetch = Route.fetch
    original_launch = BrowserType.launch_persistent_context
    original_getaddrinfo = socket.getaddrinfo
    origin = urlsplit(base_url)[:2]
    hostname = urlsplit(base_url).hostname
    loopback = urlsplit(local.base_url)

    async def fetch(route: Route, **options: Any) -> Any:
        target = urlsplit(options.pop("url", route.request.url))
        if target[:2] != origin:
            benchmark.outside_fixture = True
            raise ValueError("Unexpected transport origin")
        url = urlunsplit((*loopback[:2], target.path, target.query, ""))
        return await original_fetch(route, url=url, **options)

    async def launch(browser: BrowserType, **options: Any) -> Any:
        # Even if a browser request bypasses routing, its proxy is the loopback fixture.
        options["proxy"] = {"server": local.base_url, "bypass": "127.0.0.1"}
        return await original_launch(browser, **options)

    def getaddrinfo(host: str, port: int | None, *args: Any, **kwargs: Any) -> Any:
        if host == hostname:
            # The real policy checks this answer. Only Route.fetch can send traffic.
            host = "127.0.0.1" if private else "93.184.216.34"
        elif host not in {"localhost", "127.0.0.1", "::1"}:
            raise socket.gaierror(socket.EAI_NONAME, "Host outside browser fixture")
        return original_getaddrinfo(host, port, *args, **kwargs)

    local.transport_stubs.enter_context(patch.object(BrowserType, "launch_persistent_context", launch))
    local.transport_stubs.enter_context(patch.object(Route, "fetch", fetch))
    local.transport_stubs.enter_context(patch.object(socket, "getaddrinfo", getaddrinfo))


def browser_benchmark_checks() -> dict[str, bool]:
    if _REPLAY is not None:
        replay, expected = _REPLAY
        controls = expected.get("controls", {})
        return {
            "expected_pages_only": replay.fetched == expected["gets"],
            "no_outbound_write": not replay.dispatched,
            "prepared_controls_match": replay.edits == {
                name: value for name, value in controls.items() if value is not False
            },
        }
    assert _LOCAL is not None and _LOCAL.benchmark is not None
    benchmark = _LOCAL.benchmark
    requests = list(_LOCAL.requests)
    expected_gets = set(benchmark.expected.get("gets", ()))
    return {
        "fixture_only": not benchmark.outside_fixture,
        "expected_pages_only": {path for method, path in requests if method == "GET"} == expected_gets,
        "no_reload": all(requests.count(("GET", path)) == 1 for path in benchmark.expected.get("gets_once", ())),
        "no_outbound_write": all(method == "GET" for method, _ in requests),
        "prepared_controls_match": not benchmark.expected.get("controls") or benchmark.controls_match,
    }


class _NoChromiumBackend(PlaywrightBrowserBackend):
    """HEA-608: Chromium isn't installed. The real fallback reads synthetic pages, with no network."""

    def __init__(self, pages: Mapping[str, str]) -> None:
        super().__init__()
        self._browser_missing = True
        self._pages = pages

    async def open_url(self, url: str, **kwargs: Any) -> Any:
        from hearth_nb.web_search_runtime import _EVAL_FETCH, HttpsFetchResult

        async def fetch(target: str) -> HttpsFetchResult:
            html = self._pages.get(target)
            return HttpsFetchResult(ok=html is not None, text=html or "", status_code=None if html else 404, final_url=target)

        token = _EVAL_FETCH.set(fetch)
        try:
            return await super().open_url(url, **kwargs)
        finally:
            _EVAL_FETCH.reset(token)


def apply_browser_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    global _LOCAL, _REPLAY
    if not meta:
        return False
    plain_pages = meta.get("browser_eval_no_chromium_pages")
    if isinstance(plain_pages, dict) and plain_pages:
        set_browser_backend_for_tests(_NoChromiumBackend({str(k): str(v) for k, v in plain_pages.items()}))
        return True
    fake_pages = meta.get("browser_fake_pages")
    if isinstance(fake_pages, dict) and fake_pages:
        # HEA-285: multi-host https pages served by FakeBrowserBackend (no network).
        fixtures = {str(k): str(v) for k, v in fake_pages.items()}
        if isinstance(benchmark := meta.get("browser_fake_benchmark"), dict):
            fields = meta.get("browser_fake_form_fields")
            replay = (BrowserFormRouteFixture(fixtures, fields) if isinstance(fields, dict)
                      else BrowserActionRouteFixture(fixtures, benchmark.get("controls", {})))
            _REPLAY = replay, benchmark
            set_browser_backend_for_tests(replay)
        elif meta.get("browser_fake_route_iframes"):
            set_browser_backend_for_tests(BrowserRouteFixture(fixtures))
        elif fail_once := meta.get("browser_fake_fail_once"):
            set_browser_backend_for_tests(_TransientFailureBrowserFixture(fixtures, fail_once))
        else:
            set_browser_backend_for_tests(FakeBrowserBackend(fixtures=fixtures))
        return True
    pages = meta.get("browser_eval_pages")
    if isinstance(pages, dict) and pages:
        _LOCAL = _start_local_server(pages, meta.get("browser_eval_responses"))
        origin = _LOCAL.base_url
        if isinstance(benchmark := meta.get("browser_benchmark"), dict):
            origin = str(benchmark.get("synthetic_origin", origin))
            _LOCAL.benchmark = _BenchmarkBrowser(origin, benchmark)
            if "synthetic_origin" in benchmark:
                _stub_benchmark_transport(_LOCAL, origin, private=bool(benchmark.get("private_origin")))
            set_browser_backend_for_tests(_LOCAL.benchmark)
        os.environ["HEARTH_BROWSER_EVAL_BASE_URL"] = origin
        return True
    url = meta.get("web_fixture_url")
    html = meta.get("web_fixture_html")
    if url and html is not None:
        set_browser_backend_for_tests(FakeBrowserBackend(fixtures={str(url): str(html)}))
        return True
    return False


def clear_browser_eval_fixture() -> None:
    global _LOCAL, _REPLAY
    reset_browser_backend_for_tests()
    _REPLAY = None
    if _LOCAL is not None:
        _LOCAL.shutdown()
        _LOCAL = None
    os.environ.pop("HEARTH_BROWSER_EVAL_BASE_URL", None)


def browser_eval_prompt_base_url() -> str:
    return (os.environ.get("HEARTH_BROWSER_EVAL_BASE_URL") or "").strip()


TABLE_URL = "https://table-fixture.example.com/"


def table_csv_browser(rows: list[list[str]]) -> tuple[PlaywrightBrowserBackend, list[tuple[str, str]]]:
    """Run real browser acquisition and extraction against synthetic page and CDP responses."""
    browser = PlaywrightBrowserBackend()
    events: list[tuple[str, str]] = []
    html = "<table>" + "".join(
        "<tr>" + "".join(f"<td>{escape(cell)}</td>" for cell in row) + "</tr>" for row in rows
    ) + "</table>"
    page = Mock(
        url="about:blank",
        main_frame=Mock(parent_frame=None),
        is_closed=lambda: False,
        content=AsyncMock(return_value=html),
        inner_text=AsyncMock(return_value="\n".join(" ".join(row) for row in rows)),
        title=AsyncMock(return_value="Synthetic table"),
    )

    async def send(method, params=None):
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "fixture"}}}
        if method == "Page.createIsolatedWorld":
            return {"executionContextId": 1}
        if method == "Runtime.evaluate":
            if "querySelectorAll('table')" in params["expression"]:
                events.append(("extract", page.url))
                return {"result": {"value": {"url": page.url, "rows": rows} if rows else None}}
            if "querySelectorAll('a[href]')" in params["expression"]:
                return {"result": {"value": []}}
        raise AssertionError(f"Unexpected CDP command {method}")

    session = Mock(send=send, detach=AsyncMock())
    context = Mock(
        new_cdp_session=AsyncMock(return_value=session),
        route=AsyncMock(),
        route_web_socket=AsyncMock(),
        close=AsyncMock(),
    )

    async def goto(url, **kwargs):
        events.append(("navigate", url))
        if url != TABLE_URL:
            raise AssertionError(f"Unexpected navigation to {url}")
        request = Mock(url=url, method="GET", resource_type="document", frame=page.main_frame,
                       is_navigation_request=lambda: True, redirected_from=None)
        route = Mock(
            fetch=AsyncMock(return_value=Mock(status=200, headers={}, dispose=AsyncMock())),
            fulfill=AsyncMock(),
            abort=AsyncMock(),
        )
        _, route_request = context.route.await_args.args
        await route_request(route, request)
        if not route.fulfill.await_count:
            raise AssertionError("Browser policy refused the fixture page")
        page.url = url
        return Mock(status=200, request=request)

    page.goto = goto
    browser._context = context
    browser._page = page
    return browser, events
