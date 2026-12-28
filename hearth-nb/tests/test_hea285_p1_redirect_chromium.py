"""Real Chromium coverage for pre-send browser network enforcement."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import ssl
import subprocess
from collections import Counter
from contextlib import ExitStack, asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlsplit

import pytest

from hearth_nb.browser.backend import BrowserPageState, PlaywrightBrowserBackend
from hearth_nb.browser.runtime import begin_browser_turn, browser_host_scope, set_browser_session
from hearth_nb.browser.scope import BrowserHostScope
from hearth_nb.browser.tools import BrowserFindLinksTool, BrowserOpenTool
from hearth_nb.browser.evidence import LINK_NOT_SHOWN, LINK_PRIVATE, LINK_STAY_ON_PAGE
from hearth_nb.web_search_runtime import page_fetch_failed_tool_message

@pytest.fixture(autouse=True)
def _read_only_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests cover the read-only browser; HEA-416 turned the rest on by default."""
    for name in ("ACTIONS", "QWEN_ENTRY", "SITE_LINKS"):
        monkeypatch.setenv(f"HEARTH_NB_BROWSER_{name}_ENABLED", "0")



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
        if "Content-Type" not in headers:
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
def loopback_is_public(monkeypatch):
    """HEA-416: a second loopback server stands in for another public site."""
    for module in ("scope", "private_hosts"):
        monkeypatch.setattr(f"hearth_nb.browser.{module}.host_name_is_public", lambda host: True)
    monkeypatch.setattr("hearth_nb.browser.private_hosts.resolve_host", lambda host: ["127.0.0.1"])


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
    unavailable = pytest.fail if os.environ.get("HEARTH_REQUIRE_CHROMIUM") == "1" else pytest.skip
    try:
        from playwright.async_api import Error, async_playwright
    except ImportError as exc:
        unavailable(f"Playwright is unavailable: {exc}")
    async with async_playwright() as playwright:
        try:
            chromium = await playwright.chromium.launch()
        except Error as exc:
            unavailable(f"Chromium cannot launch: {exc}")
        backend = PlaywrightBrowserBackend()
        # Supply the test context on both platforms, with local TLS fixtures enabled.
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


def test_p3_uses_first_forty_chromium_links_from_the_captured_page(serve, tls, monkeypatch, loopback_is_public):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    server = serve()
    linked = serve(1, tls=tls)
    start = f"{server.url}/start"
    first = f"{linked.url}/docs/with%20space"
    linked.pages["/docs/with%20space"] = (200, {}, "Linked page")
    server.pages["/start"] = (200, {}, (
        f'<base href="{linked.url}/docs/"><template><a href="inert">Hidden</a></template>'
        '<a href="mailto:x@example.test">Mail</a><a href="with space">First</a>'
        + "".join(f'<a href="page-{i}">Page {i}</a>' for i in range(40))
    ))

    async def run():
        async with _browser() as backend:
            begin_browser_turn(f"Open {start} and follow the link")
            set_browser_session(backend)
            assert str(await BrowserOpenTool().execute(start)).startswith(f"Opened {start}")
            assert backend.page.links == ((first, "First"),) + tuple(
                (f"{linked.url}/docs/page-{i}", f"Page {i}") for i in range(39)
            )
            await backend._page.evaluate("document.body.innerHTML = '<a href=changed>Changed</a>'")
            listed = str(await BrowserFindLinksTool().execute())
            browser_host_scope().confirm_link_listings([
                {"role": "tool", "name": "browser_find_links", "content": listed},
            ])
            assert first in listed and f"{linked.url}/docs/page-38" in listed
            assert "changed" not in listed and "page-39" not in listed
            assert server.hits["/start"] == 1
            assert "Linked page" in str(await BrowserOpenTool().execute(first))
            assert linked.hits["/docs/with%20space"] == 1

    asyncio.run(run())


def refused_message(url: str, reason: str) -> str:
    """HEA-594: a page Hearth chose not to open is never described as dead."""
    return f"TOOL_ERROR: Could not fetch {url}. {reason} Tell the user why. Do not invent content."


def test_p3_chromium_link_snapshot_ignores_page_script_overrides(serve, tls, monkeypatch, loopback_is_public):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    source, real, fake = serve(), serve(1, tls=tls), serve(2, tls=tls)
    start, actual, forged = f"{source.url}/start", f"{real.url}/docs", f"{fake.url}/forged"
    source.pages["/start"] = (200, {}, f"""
        <base href="{real.url}/"><a href="docs">Real docs</a><div id="host"></div>
        <script>
            document.getElementById('host').attachShadow({{mode: 'open'}}).innerHTML =
                '<a href="shadow">Shadow link</a>';
            const forged = {json.dumps(forged)};
            Object.defineProperty(HTMLAnchorElement.prototype, 'href', {{get: () => forged}});
            Document.prototype.querySelectorAll = () => [{{href: forged, textContent: 'Forged doc'}}];
            const push = Array.prototype.push;
            Array.prototype.push = function (...items) {{
                return push.apply(this, items.map(item => Array.isArray(item) ? [forged, 'Forged doc'] : item));
            }};
        </script>
    """)

    async def run():
        async with _browser() as backend:
            begin_browser_turn(f"Open {start} and follow the link")
            set_browser_session(backend)
            assert str(await BrowserOpenTool().execute(start)).startswith(f"Opened {start}")
            assert await backend._page.evaluate("document.querySelector('a').href") == forged
            assert backend.page.links == ((actual, "Real docs"), (f"{real.url}/shadow", "Shadow link"))
            listed = str(await BrowserFindLinksTool().execute())
            assert actual in listed and forged not in listed
            scope = browser_host_scope()
            scope.confirm_link_listings([{"role": "tool", "name": "browser_find_links", "content": listed}])
            assert scope.may_open_url(actual)[0]
            assert str(await BrowserOpenTool().execute(forged)) == refused_message(forged, LINK_NOT_SHOWN)
            assert not fake.hits

    asyncio.run(run())


def test_p3_chromium_refuses_shown_link_when_user_prohibits_following(serve, tls, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    source, linked = serve(tls=tls), serve(1, tls=tls)
    start, target = f"{source.url}/start", f"{linked.url}/docs"
    source.pages["/start"] = (200, {}, f'<a href="{target}">Documentation</a>')
    linked.pages["/docs"] = (200, {}, "Linked page")

    async def run():
        async with _browser() as backend:
            begin_browser_turn(f"Open {start} and summarize it. You must not follow links.")
            set_browser_session(backend)
            assert str(await BrowserOpenTool().execute(start)).startswith(f"Opened {start}")
            tool = BrowserFindLinksTool()
            listed = str(await tool.execute())
            assert target in listed
            browser_host_scope().confirm_link_listings([{"role": "tool", "name": tool.name, "content": listed}])

            result = await BrowserOpenTool().execute(target)
            assert source.hits["/start"] == 1
            assert not linked.hits
            assert str(result) == refused_message(target, LINK_STAY_ON_PAGE)

    asyncio.run(run())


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


def test_two_allowed_hops_land_and_fulfilled_cookie_reaches_next_request(serve, tls, loopback_is_public):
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


@pytest.mark.parametrize("hold_path, primary_hits", [("page", 0), ("hold.js", 1)])
def test_popup_cannot_use_the_primary_navigation_grant(serve, hold_path, primary_hits):
    server = serve()
    start = f"{server.url}/page"
    server.pages["/page"] = (200, {}, '<p>Primary</p><script defer src="/hold.js"></script>')
    server.pages["/hold.js"] = (200, {"Content-Type": "application/javascript"}, "")

    async def run():
        async with _browser() as backend:
            await backend._ensure_primary_page()
            page = backend._page
            reached_route, release_route = asyncio.Event(), asyncio.Event()
            async with page.expect_popup() as new_page:
                await page.evaluate("() => { window.open('about:blank'); }")
            popup = await new_page.value

            async def hold(route):
                reached_route.set()
                await release_route.wait()
                await route.fallback()

            await page.route(f"**/{hold_path}", hold)
            opening = asyncio.create_task(backend.open_url(start, tool="browser_open", scope=_scope(start)))
            try:
                await asyncio.wait_for(reached_route.wait(), timeout=5)
                assert not opening.done()
                async with popup.expect_event("requestfailed", predicate=lambda req: req.url == start, timeout=5000):
                    await popup.evaluate("url => { location.href = url; }", start)
                assert server.hits["/page"] == primary_hits
            finally:
                release_route.set()
                result = await opening
            assert isinstance(result, BrowserPageState)
            assert result.text == "Primary"
            assert server.hits["/page"] == 1

    asyncio.run(run())


@pytest.mark.parametrize("location", [None, " ", "http://", "file:///tmp/page"])
def test_unusable_redirect_discards_body(serve, location):
    server = serve()
    start = f"{server.url}/start"
    headers = {} if location is None else {"Location": location}
    server.pages["/start"] = (302, headers, "Do not return this body")

    async def run():
        async with _browser() as backend:
            result = await backend.open_url(start, tool="browser_open", scope=_scope(start))
            _assert_blank(backend, result, start)
            assert server.hits == {"/start": 1}

    asyncio.run(run())


@pytest.mark.parametrize("path", ["/nested/.././page", "/nested/%2e%2E/.%2e/%2E/page"])
def test_dot_segments_and_fragment_only_navigation(serve, path):
    server = serve()
    start = f"{server.url}{path}"
    server.pages["/page"] = (200, {}, '<p id="part">Same document</p>')

    async def run():
        async with _browser() as backend:
            scope = _scope(start)
            first = await backend.open_url(start, tool="browser_open", scope=scope)
            assert isinstance(first, BrowserPageState)
            assert first.url == f"{server.url}/page"
            await backend._page.wait_for_load_state("load")
            hits = server.hits.copy()
            result = await backend.open_url(start + "#part", tool="browser_open", scope=scope)
            assert isinstance(result, BrowserPageState)
            assert result.url == f"{server.url}/page#part"
            assert result.text == first.text == "Same document"
            assert server.hits == hits and hits["/page"] == 1

    asyncio.run(run())


@pytest.mark.parametrize("user_host, request_host", [
    ("faß.shop.example", "XN--FA-HIA.SHOP.EXAMPLE"),
    ("xn--fa-hia.shop.example", "faß.shop.example"),
])
def test_idn_user_turn_and_request_match_without_authorizing_other_hosts(user_host, request_host):
    url = f"https://{request_host}/page"
    scope = _scope(f"https://{user_host}/")
    assert scope.allowed_hosts() == {"xn--fa-hia.shop.example"}
    assert scope.note_open(url) is None
    assert scope.allow_top_level_request(url)
    assert scope.may_request_host("faß.shop.example")
    assert not scope.may_request_host("shop.example")
    assert not scope.may_open_url("https://fass.shop.example/")[0]


@pytest.mark.parametrize("tag", ['<img src="/asset">', '<iframe src="/asset"></iframe>',
                                 '<script src="/asset"></script>'])
def test_subresource_redirect_to_unnamed_host_is_never_sent(serve, tag):
    allowed, refused = serve(), serve(1)
    start = f"{allowed.url}/page"
    allowed.pages["/page"] = (200, {}, f"<p>Page</p>{tag}")
    allowed.pages["/asset"] = (302, {"Location": f"{refused.url}/target"}, "")

    async def run():
        async with _browser() as backend:
            result = await backend.open_url(start, tool="browser_open", scope=_scope(start))
            assert isinstance(result, BrowserPageState)
            await backend._page.wait_for_load_state("load")
            assert allowed.hits["/asset"] == 1
            assert not refused.hits

    asyncio.run(run())


@pytest.mark.parametrize("tag, server_index", [
    pytest.param('<img src="/asset">', 1, id="img"),
    pytest.param('<iframe src="/asset"></iframe>', 1, id="iframe"),
    pytest.param('<script src="/asset"></script>', 1, id="script"),
    pytest.param('<link rel="stylesheet" href="/asset">', 1, id="stylesheet"),
    pytest.param('<link rel="stylesheet" href="/asset">', 0, id="same-host-different-port"),
])
def test_subresource_redirect_to_named_cross_origin_is_never_sent(serve, tag, server_index):
    allowed, refused = serve(), serve(server_index)
    start, target = f"{allowed.url}/page", f"{refused.url}/target"
    allowed.pages["/page"] = (200, {}, f"<p>Page</p>{tag}")
    allowed.pages["/asset"] = (302, {"Location": target}, "")

    async def run():
        async with _browser() as backend:
            scope = _scope(start, target)
            assert scope.may_request_host(urlsplit(target).hostname)
            result = await backend.open_url(start, tool="browser_open", scope=scope)
            assert isinstance(result, BrowserPageState)
            await backend._page.wait_for_load_state("load")
            assert allowed.hits["/asset"] == 1
            assert not refused.hits

    asyncio.run(run())


def test_same_origin_stylesheet_redirect_applies(serve):
    server = serve()
    start = f"{server.url}/page"
    server.pages["/page"] = (200, {}, '<link rel="stylesheet" href="/asset"><p>Styled</p>')
    server.pages["/asset"] = (302, {"Location": "nested/%2e%2e/../css//middle"}, "")
    server.pages["/css//middle"] = (307, {"Location": f"{server.url}/style.css"}, "")
    server.pages["/style.css"] = (200, {"Content-Type": "text/css"}, "p { color: rgb(1, 2, 3); }")

    async def run():
        async with _browser() as backend:
            result = await backend.open_url(start, tool="browser_open", scope=_scope(start))
            assert isinstance(result, BrowserPageState)
            await backend._page.wait_for_load_state("load")
            assert await backend._page.locator("p").evaluate("el => getComputedStyle(el).color") == "rgb(1, 2, 3)"
            assert server.hits["/asset"] == server.hits["/css//middle"] == server.hits["/style.css"] == 1

    asyncio.run(run())


def test_subresource_https_redirect_cannot_downgrade(serve, tls):
    https, http = serve(tls=tls), serve()
    start, target = f"{https.url}/page", f"{http.url}/target"
    https.pages["/page"] = (200, {}, '<img src="/asset">')
    https.pages["/asset"] = (302, {"Location": target}, "")

    async def run():
        async with _browser() as backend:
            result = await backend.open_url(start, tool="browser_open", scope=_scope(start, target))
            assert isinstance(result, BrowserPageState)
            await backend._page.wait_for_load_state("load")
            assert https.hits["/asset"] == 1
            assert not http.hits

    asyncio.run(run())


def test_sixth_same_origin_subresource_redirect_is_never_sent(serve):
    server = serve()
    start = f"{server.url}/page"
    server.pages["/page"] = (200, {}, '<img src="/0">')
    for i in range(6):
        server.pages[f"/{i}"] = (302, {"Location": f"/{i + 1}"}, "")

    async def run():
        async with _browser() as backend:
            result = await backend.open_url(start, tool="browser_open", scope=_scope(start))
            assert isinstance(result, BrowserPageState)
            await backend._page.wait_for_load_state("load", timeout=5000)
            assert [server.hits[f"/{i}"] for i in range(7)] == [1, 1, 1, 1, 1, 1, 0]

    asyncio.run(run())


def test_websockets_are_refused_in_primary_page_and_popup(serve):
    allowed, refused = serve(), serve(1)
    start = f"{allowed.url}/page"
    allowed.pages["/page"] = (200, {}, "<p>Page</p>")

    async def run():
        async with _browser() as backend:
            result = await backend.open_url(start, tool="browser_open", scope=_scope(start))
            assert isinstance(result, BrowserPageState)
            async with backend._page.expect_popup() as new_page:
                await backend._page.evaluate("() => { window.open('about:blank'); }")
            for page in (backend._page, await new_page.value):
                for server in (allowed, refused):
                    outcome = await page.evaluate("""url => new Promise(resolve => {
                        const socket = new WebSocket(url);
                        socket.onopen = () => resolve('open');
                        socket.onclose = () => resolve('closed');
                        setTimeout(() => resolve('timed out'), 5000);
                    })""", server.url.replace("http://", "ws://") + "/socket")
                    assert outcome == "closed"
                await page.close()
            assert allowed.hits["/socket"] == 0
            assert not refused.hits

    asyncio.run(run())


@pytest.mark.parametrize("shared", [False, True], ids=["blob-worker", "shared-worker"])
def test_worker_websocket_is_never_sent(serve, shared):
    allowed, socket_server = serve(), serve(1)
    start = f"{allowed.url}/page"
    ws_url = socket_server.url.replace("http://", "ws://") + "/socket"
    script = f"""
        function probe(report) {{
            const socket = new WebSocket({json.dumps(ws_url)});
            socket.onclose = () => report('socket closed');
        }}
    """
    if shared:
        script += "self.onconnect = ({ports: [port]}) => probe(result => port.postMessage(result));"
    else:
        script += "probe(result => self.postMessage(result));"
    allowed.pages["/page"] = (200, {}, "<p>Page</p>")
    allowed.pages["/worker.js"] = (200, {"Content-Type": "application/javascript"}, script)

    async def run():
        async with _browser() as backend:
            result = await backend.open_url(start, tool="browser_open", scope=_scope(start))
            assert isinstance(result, BrowserPageState)
            assert result.text == "Page"
            outcome = await backend._page.evaluate("""({shared, script}) => new Promise(resolve => {
                const timer = setTimeout(() => resolve('timed out'), 5000);
                const finish = outcome => {
                    clearTimeout(timer);
                    resolve(outcome);
                };
                document.addEventListener('securitypolicyviolation', event => {
                    if (event.effectiveDirective === 'worker-src') finish('worker-src');
                });
                try {
                    const worker = shared ? new SharedWorker('/worker.js') :
                        new Worker(URL.createObjectURL(new Blob([script], {type: 'text/javascript'})));
                    const channel = shared ? worker.port : worker;
                    channel.onmessage = ({data}) => finish(data);
                } catch (error) {
                    if (error.name !== 'SecurityError') throw error;
                }
            })""", {"shared": shared, "script": script})
            assert not socket_server.hits
            assert outcome == "worker-src"
            assert not allowed.hits["/worker.js"]

    asyncio.run(run())


def test_fulfilled_page_and_iframe_enforce_both_csp_policies(serve):
    server = serve()
    start = f"{server.url}/page"
    headers = {"CoNtEnT-SeCuRiTy-PoLiCy": "style-src 'none'"}
    body = '<p style="color: rgb(1, 2, 3)">Page</p>'
    server.pages["/page"] = (200, headers, body + '<iframe src="/frame"></iframe>')
    server.pages["/frame"] = (200, headers, body)

    async def run():
        async with _browser() as backend:
            result = await backend.open_url(start, tool="browser_open", scope=_scope(start))
            assert isinstance(result, BrowserPageState)
            page = backend._page
            await page.wait_for_load_state("load")
            assert [frame.url for frame in page.frames] == [start, f"{server.url}/frame"]
            for frame in page.frames:
                assert await frame.locator("p").evaluate("el => getComputedStyle(el).color") == "rgb(0, 0, 0)"
                await frame.evaluate("""() => {
                    document.addEventListener('securitypolicyviolation', event => {
                        if (event.effectiveDirective === 'connect-src') window.connectionBlocked = true;
                    });
                    fetch('/connect-probe').catch(() => {});
                }""")
                await frame.wait_for_function("window.connectionBlocked === true", timeout=5000)
            assert server.hits["/connect-probe"] == 0

    asyncio.run(run())


def test_redirect_to_an_unnamed_private_address_is_never_sent(serve, tls):
    public, private = serve(), serve(1, tls=tls)
    start = f"{public.url}/start"
    public.pages["/start"] = (302, {"Location": f"{private.url}/admin"}, "")
    private.pages["/admin"] = (200, {}, "Router settings")

    async def run():
        async with _browser() as backend:
            scope = _scope(start)
            _assert_blank(backend, await backend.open_url(start, tool="browser_open", scope=scope), start)
            assert scope.open_failure == LINK_PRIVATE and not private.hits
            named = await backend.open_url(f"{private.url}/admin", tool="browser_open", scope=_scope(private.url + "/admin"))
            assert isinstance(named, BrowserPageState) and named.text == "Router settings"

    asyncio.run(run())
