"""Real Chromium coverage for pre-send main-frame enforcement."""

from __future__ import annotations

import asyncio
import json
import socket
import ssl
import subprocess
from collections import Counter
from contextlib import ExitStack, asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from hearth_nb.browser.backend import BrowserPageState, PlaywrightBrowserBackend
from hearth_nb.browser.scope import BrowserHostScope
from hearth_nb.web_search_runtime import page_fetch_failed_tool_message

pytest.importorskip("playwright")
from playwright.async_api import Error, async_playwright


class _Server(ThreadingHTTPServer):
    def __init__(self, address, host, tls):
        if ":" in address:
            self.address_family = socket.AF_INET6
        super().__init__((address, 0), _Handler)
        if tls:
            self.socket = tls.wrap_socket(self.socket, server_side=True)
        self.url = f"{'https' if tls else 'http'}://{host}:{self.server_port}"
        self.hits = Counter()
        self.cookies = {}
        self.pages = {}


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.hits[self.path] += 1
        self.server.cookies[self.path] = self.headers.get("Cookie")
        status, headers, body = self.server.pages.get(self.path, (404, {}, ""))
        if status is None:
            return  # Close the connection without a response.
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass


@pytest.fixture
def serve():
    addresses = [(f"127.0.0.{i}", f"127.0.0.{i}") for i in range(1, 5)]
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.2", 0))
        except OSError:
            # macOS often has only one IPv4 loopback address. These spellings
            # reach loopback in Chromium and in Playwright's Node driver.
            addresses = [
                ("127.0.0.1", "127.0.0.1"),
                ("127.0.0.1", "localhost"),
                ("127.0.0.1", "[::ffff:7f00:1]"),
                ("::1", "[::1]"),
            ]

    with ExitStack() as stack:
        def start(index=0, *, tls=None):
            server = _Server(*addresses[index], tls)
            stack.callback(server.server_close)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            stack.callback(thread.join)
            stack.callback(server.shutdown)
            return server

        yield start


@pytest.fixture
def tls(tmp_path):
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", "/CN=localhost", "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    return context


@asynccontextmanager
async def _browser():
    async with async_playwright() as playwright:
        try:
            chromium = await playwright.chromium.launch()
        except Error as exc:
            pytest.skip(f"Chromium cannot launch: {exc}")
        backend = PlaywrightBrowserBackend()
        backend._playwright = playwright
        backend._context = await chromium.new_context(
            ignore_https_errors=True, accept_downloads=False, service_workers="block",
        )
        try:
            await backend._install_route_policy()
            yield backend
        finally:
            await backend.close()


def _scope(*urls):
    return BrowserHostScope(user_turn_text="Open " + " ".join(urls))


def _assert_blank(backend, result, url):
    assert result == page_fetch_failed_tool_message(url)
    assert backend.page is None
    assert backend._page.url == "about:blank"


def test_fourth_host_is_never_sent(serve):
    servers = [serve(i) for i in range(4)]
    urls = [f"{server.url}/page" for server in servers]
    for server, target in zip(servers, urls[1:]):
        server.pages["/page"] = (302, {"Location": target}, "")
    servers[3].pages["/page"] = (200, {}, "Fourth host")

    async def run():
        async with _browser() as backend:
            result = await backend.open_url(urls[0], tool="browser_open", scope=_scope(*urls))
            _assert_blank(backend, result, urls[0])
            assert [server.hits["/page"] for server in servers] == [1, 1, 1, 0]
            assert not servers[3].hits

    asyncio.run(run())


def test_https_redirect_cannot_downgrade_even_to_a_named_host(serve, tls):
    https, http = serve(tls=tls), serve()
    start, target = f"{https.url}/start", f"{http.url}/target"
    https.pages["/start"] = (302, {"Location": target}, "")

    async def run():
        async with _browser() as backend:
            result = await backend.open_url(start, tool="browser_open", scope=_scope(start, target))
            _assert_blank(backend, result, start)
            assert https.hits["/start"] == 1
            assert not http.hits

    asyncio.run(run())


def test_two_allowed_hops_land_and_fulfilled_cookie_reaches_next_request(serve, tls):
    start_server, final_server = serve(), serve(1, tls=tls)
    start, final = f"{start_server.url}/start", f"{final_server.url}/end"
    start_server.pages["/start"] = (302, {"Location": "/middle"}, "")
    start_server.pages["/middle"] = (307, {"Location": final}, "")
    final_server.pages["/end"] = (200, {"Set-Cookie": "p1=present; Path=/; Secure; HttpOnly"}, "<p>Final page</p>")
    final_server.pages["/again"] = (200, {}, "<p>Next page</p>")

    async def run():
        async with _browser() as backend:
            scope = _scope(start)
            result = await backend.open_url(start, tool="browser_open", scope=scope)
            assert isinstance(result, BrowserPageState)
            assert result.url == final
            assert result.text == "Final page"
            assert start_server.hits["/start"] == start_server.hits["/middle"] == final_server.hits["/end"] == 1

            result = await backend.open_url(f"{final_server.url}/again", tool="browser_open", scope=scope)
            assert isinstance(result, BrowserPageState)
            assert final_server.cookies["/again"] == "p1=present"

    asyncio.run(run())


def test_page_initiated_navigation_is_never_sent(serve):
    allowed, refused = serve(), serve(1)
    start, target = f"{allowed.url}/start", f"{refused.url}/target"
    allowed.pages["/start"] = (200, {}, f"<script>function leave() {{ location.href = {json.dumps(target)}; }}</script>")

    async def run():
        async with _browser() as backend:
            result = await backend.open_url(start, tool="browser_open", scope=_scope(start))
            assert isinstance(result, BrowserPageState)
            async with backend._page.expect_event("requestfailed", predicate=lambda req: req.url == target):
                await backend._page.evaluate("leave()")
            assert not refused.hits

    asyncio.run(run())


def test_sixth_redirect_is_never_sent(serve):
    server = serve()
    for i in range(6):
        server.pages[f"/{i}"] = (302, {"Location": f"/{i + 1}"}, "")
    start = f"{server.url}/0"

    async def run():
        async with _browser() as backend:
            result = await backend.open_url(start, tool="browser_open", scope=_scope(start))
            _assert_blank(backend, result, start)
            assert [server.hits[f"/{i}"] for i in range(7)] == [1, 1, 1, 1, 1, 1, 0]

    asyncio.run(run())


def test_fetch_error_discards_previous_content_and_blanks_page(serve):
    server = serve()
    server.pages["/start"] = (200, {}, "<p>Previous page</p>")
    server.pages["/fail"] = (None, {}, "")
    start, fail = f"{server.url}/start", f"{server.url}/fail"

    async def run():
        async with _browser() as backend:
            scope = _scope(start)
            result = await backend.open_url(start, tool="browser_open", scope=scope)
            assert isinstance(result, BrowserPageState)
            result = await backend.open_url(fail, tool="browser_open", scope=scope)
            _assert_blank(backend, result, fail)
            assert server.hits["/fail"] == 1

    asyncio.run(run())
