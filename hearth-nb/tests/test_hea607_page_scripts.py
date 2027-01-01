"""HEA-607: read requests run the page's scripts; requests that change something never do."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hearth_nb.browser import backend as browser_backend
from hearth_nb.browser.actions import BrowserClickTool
from hearth_nb.browser.evidence import PAGE_SENT_AWAY
from hearth_nb.browser.page_scripts import NO_SCRIPTS_NOTE, NOT_LOADED_NOTE, is_placeholder, missing_content_note
from hearth_nb.browser.runtime import begin_browser_turn, browser_session, close_browser_turn_session
from hearth_nb.browser.scope import BrowserHostScope
from hearth_nb.browser.tools import BrowserFindLinksTool, BrowserOpenTool

_SHOP = "<title>Shop</title><div id=a>Loading</div><script>%s</script>"
_PRICE = "document.getElementById('a').textContent='Price is $42'"
_HOSTILE = """<h1>Fernway Supply</h1><p id=a>Open 9 to 6</p>
<form id=f method=post action=/posted><input name=x value=1></form><form id=g action=/got><input name=x value=1></form>
<script>
const tries = [() => fetch('/fetched'), () => fetch('/fetched', {method: 'POST', body: 'x'}), () => navigator.sendBeacon('/beacon', 'x'),
  () => { const x = new XMLHttpRequest(); x.open('GET', '/xhr'); x.send(); },
  () => new WebSocket(location.origin.replace('http', 'ws') + '/socket'), () => new EventSource('/events'),
  () => open('/popup'), () => f.submit(), () => g.submit(), () => { location.href = '/moved'; }];
function go() { for (const t of tries) { try { Promise.resolve(t()).catch(() => 0); } catch (e) {} } }
START addEventListener('load', go); setTimeout(go, 50); setTimeout(go, 400);
</script>"""
_PAGES = {
    "/now": _SHOP % _PRICE,
    "/later": _SHOP % f"setTimeout(() => {{ {_PRICE} }}, 500)",
    "/never": _SHOP % "",
    "/edit": '<input type=checkbox id=big><label for=big>Large text</label><p id=a>Hours 9 to 6</p>'
             "<script>document.getElementById('a').textContent='changed by script'</script>",
    "/hostile": _HOSTILE.replace("START", ""),
    "/hostile-early": _HOSTILE.replace("START", "go();"),
    "/moves-early": "<h1>Fernway Supply</h1><script>location.href='/moved'</script>",
    "/posts-early": "<h1>Fernway Supply</h1><form id=f method=post action=/posted></form><script>f.submit()</script>",
}


@pytest.fixture(scope="module")
def chromium():
    """The tools report a missing browser as a page that won't open, so look for it first."""
    unavailable = pytest.fail if os.environ.get("HEARTH_REQUIRE_CHROMIUM") == "1" else pytest.skip
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        unavailable("Playwright is not installed")
    with sync_playwright() as playwright:
        installed = os.path.exists(playwright.chromium.executable_path)
    if not installed:
        unavailable("Chromium is not installed")


def _enable_browser(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    if sys.platform != "darwin":
        class MacOS:
            platform = "darwin"

            def __getattr__(self, name):
                return getattr(sys, name)

        monkeypatch.setattr(browser_backend, "sys", MacOS())


@pytest.fixture
def site(monkeypatch, chromium):
    _enable_browser(monkeypatch)
    hits: list[tuple[str, str]] = []
    cookies: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def _serve(self):
            hits.append((self.command, self.path))
            body = ("<!doctype html>" + _PAGES.get(self.path, "<p>other page</p>")).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            if self.path == "/cookie":
                self.send_header("Set-Cookie", "visit=fernway; Max-Age=9999")
            cookies.append(self.headers.get("Cookie") or "")
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _serve

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.hits = hits
    server.cookies = cookies
    server.base = f"http://127.0.0.1:{server.server_port}"
    yield server
    server.shutdown()
    server.server_close()


def _chat(site, path: str, request: str, then=None) -> str:
    async def run():
        begin_browser_turn(request.replace("PAGE", site.base + path))
        try:
            result = str(await BrowserOpenTool().execute(url=site.base + path))
            if then is not None:
                await then(browser_session())
            return result
        finally:
            await close_browser_turn_session()

    return asyncio.run(run())


@pytest.mark.parametrize("path", ["/now", "/later"])
def test_read_request_sees_what_the_script_shows(site, path):
    result = _chat(site, path, "Open PAGE and tell me the price")
    assert "Price is $42" in result and "Loading" not in result
    assert NOT_LOADED_NOTE not in result


def test_hea734_listing_fetches_price_after_url_update_and_blocks_cross_origin_redirect(chromium, monkeypatch):
    from hearth_nb_dev.eval.browser_fixture import (
        apply_browser_eval_fixture,
        browser_benchmark_checks,
        browser_eval_prompt_base_url,
        clear_browser_eval_fixture,
    )

    _enable_browser(monkeypatch)
    monkeypatch.setenv("HEARTH_NB_BROWSER_SAME_ORIGIN_DATA_ENABLED", "1")
    monkeypatch.delenv("HEARTH_NB_EGRESS_PROXY_PORT", raising=False)
    origin = "https://fernway-lighting.example"
    fixture = {
        "browser_eval_pages": {
            "/listing": """<p id="price">Loading</p>
                <script>
                history.replaceState(null, '', '/listing?variant=brass');
                async function load() {
                    const price = await fetch('/variant-price').then(response => response.text());
                    const status = await fetch('/availability').then(
                        () => 'Redirect reached', () => 'Redirect blocked');
                    document.getElementById('price').textContent = price + ' | ' + status;
                }
                load();
                </script>""",
            "/variant-price": "Price is $61.25",
        },
        "browser_eval_responses": {
            "/availability": {"status": 302, "location": f"{origin}:444/stock"},
        },
        "browser_benchmark": {
            "synthetic_origin": origin,
            "gets": ["/listing", "/variant-price", "/availability"],
        },
    }

    async def run():
        try:
            apply_browser_eval_fixture(fixture)
            url = browser_eval_prompt_base_url() + "/listing"
            begin_browser_turn(f"Open {url} and tell me the price")
            result = str(await BrowserOpenTool().execute(url=url))
            assert "Price is $61.25 | Redirect blocked" in result
            checks = browser_benchmark_checks()
            assert all(checks.values()), checks
        finally:
            await close_browser_turn_session()
            clear_browser_eval_fixture()

    asyncio.run(run())


def test_page_that_never_fills_in_says_so(site):
    async def check(session):
        # "No links found" would make the reply checker answer "There are no links on this page."
        assert str(await BrowserFindLinksTool().execute()) == NOT_LOADED_NOTE

    started = time.monotonic()
    assert NOT_LOADED_NOTE in _chat(site, "/never", "Open PAGE and tell me the price", check)
    assert time.monotonic() - started < 30


def test_edit_request_keeps_the_script_free_page(site):
    async def check(session):
        assert not session.scripts_ran
        result = await BrowserClickTool().execute(target="#big")
        assert "No form was submitted" in str(result) or result.is_error  # Gate rules are covered elsewhere.

    result = _chat(site, "/edit", "Open PAGE and click #big", check)
    assert "Hours 9 to 6" in result and "changed by script" not in result
    assert NO_SCRIPTS_NOTE in result


def test_page_with_scripts_refuses_edits(site):
    async def check(session):
        assert session.scripts_ran
        assert await session.action_snapshot("#big") is None

    assert "changed by script" in _chat(site, "/edit", "Open PAGE and tell me the hours", check)


def test_page_script_cannot_send_or_navigate(site):
    async def check(session):
        await asyncio.sleep(1.2)
        assert session._page.url == site.base + "/hostile"
        assert len(session._context.pages) == 1

    result = _chat(site, "/hostile", "Open PAGE and tell me the hours", check)
    assert [hit for hit in site.hits if hit[1] != "/favicon.ico"] == [("GET", "/hostile")]
    assert "Open 9 to 6" in result


@pytest.mark.parametrize("path", ["/hostile-early", "/moves-early", "/posts-early"])
def test_page_that_sends_the_browser_away_while_loading_fails_fast(site, path):
    started = time.monotonic()
    result = _chat(site, path, "Open PAGE and tell me the hours")
    assert [hit for hit in site.hits if hit[1] != "/favicon.ico"] == [("GET", path)]
    assert PAGE_SENT_AWAY in result
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("request_text,edits", [
    ("Open https://a.example/ and tell me the price", False),
    ("Click the pricing link on https://a.example/ and tell me the price", False),
    ("Open https://a.example/order and check the price. Don't submit anything.", False),
    ("What type of lamp is on https://a.example/?", False),
    ("Open https://a.example/ and click #large-text", True),
    ("Fill in the form on https://a.example/", True),
    ("Go to https://a.example/ and add the lamp to my cart", True),
    ("Can you reserve a table on https://a.example/", True),
])
def test_edit_requests_are_recognized(monkeypatch, request_text, edits):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    assert BrowserHostScope(user_turn_text=request_text).edits_requested is edits


@pytest.mark.parametrize("text,placeholder", [
    ("", True), ("Loading...", True), ("You need to enable JavaScript to run this app.", True),
    ("Price is $42", False), ("Loading dock hours: 9 to 5. Call us.", False),
])
def test_placeholder_text(text, placeholder):
    assert is_placeholder(text) is placeholder


def test_note_needs_a_script_and_little_text():
    assert missing_content_note("<p>Hi</p>", "Hi", scripts_ran=False) == ""
    assert missing_content_note("<script></script>", "Hi", scripts_ran=False) == NO_SCRIPTS_NOTE
    assert missing_content_note("<script></script>", "word " * 40, scripts_ran=False) == ""
    assert missing_content_note("<script></script>", "Price is $42", scripts_ran=True) == ""


def test_a_site_that_sets_a_cookie_does_not_hold_up_the_end_of_the_turn(site):
    """HEA-640: with an on-disk profile, Chromium spent 10 seconds saving cookies that Hearth then deleted."""
    async def run():
        begin_browser_turn(f"Open {site.base}/cookie and {site.base}/now and tell me what they say")
        try:
            await BrowserOpenTool().execute(url=site.base + "/cookie")
            await BrowserOpenTool().execute(url=site.base + "/now")
            profile = browser_session()._profile_dir
            on_disk = [path for path in profile.rglob("*") if path.is_file() and b"fernway" in path.read_bytes()]
        finally:
            started = time.monotonic()
            await close_browser_turn_session()
        return time.monotonic() - started, on_disk, profile.exists()

    seconds, on_disk, left_behind = asyncio.run(run())
    assert "visit=fernway" in site.cookies[-1]  # The cookie still works between pages of one turn.
    assert seconds < 5
    assert not on_disk and not left_behind

    site.cookies.clear()
    _chat(site, "/now", "Open PAGE and tell me what it says")
    assert not any(site.cookies)  # The next turn starts clean.
