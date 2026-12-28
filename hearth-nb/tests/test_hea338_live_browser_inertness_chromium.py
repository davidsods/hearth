"""Verify that unapproved browser actions leave live Chromium and the server idle."""

from __future__ import annotations

import asyncio
import errno
import os
import sys
from collections import Counter
from contextlib import ExitStack, asynccontextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import AsyncMock, Mock

import pytest

from hearth_nb.approvals import ApprovalGate, bind_approval_user_id
from hearth_nb.approvals_store import ApprovalsStore
from hearth_nb.browser import backend as browser_backend
from hearth_nb.browser.actions import (
    ACTION_REFUSAL,
    BrowserClickTool,
    BrowserFillTool,
    BrowserSubmitTool,
    classify_action,
)
from hearth_nb.browser.runtime import begin_browser_turn, set_browser_session, take_browser_session
from hearth_nb.browser.tools import BrowserOpenTool

_CHAT, _SENDER = "1001", "1002"
_FRAGMENT = {"target": "#jump"}
_PAGE = """
<!doctype html><title>Action fixture</title><link rel="icon" href="data:,">
<a id="jump" href="#section">Jump to section</a>
<h2 id="section">Section</h2>
<button id="script-probe" type="button" onclick="this.setAttribute('data-ran', 'true')">Script probe</button>
<form id="form" action="/submitted" method="post">
  <a id="in-form" href="#section">Jump from form</a>
  <input id="field" name="note" value="initial">
  <button id="send" type="submit">Send</button>
</form>
"""
_INSTALL_SPIES = """(() => {
    const counts = {click: 0, hashchange: 0, mutations: 0, submit: 0};
    document.addEventListener('click', () => counts.click++, true);
    document.addEventListener('submit', () => counts.submit++, true);
    window.addEventListener('hashchange', () => {
        counts.hashchange++;
        document.querySelector('#section').setAttribute('data-visited', 'true');
    });
    const observer = new MutationObserver(records => counts.mutations += records.length);
    observer.observe(document.documentElement, {
        subtree: true, attributes: true, childList: true, characterData: true,
    });
    window.actionState = () => {
        counts.mutations += observer.takeRecords().length;
        return {counts, url: location.href, html: document.documentElement.outerHTML,
                value: document.querySelector('#field').value};
    };
})()"""
_NO_EVENTS = {"click": 0, "hashchange": 0, "mutations": 0, "submit": 0}


class _Server(ThreadingHTTPServer):
    def __init__(self, address):
        super().__init__((address, 0), _Handler)
        self.url = f"http://{address}:{self.server_port}"
        self.hits = Counter()
        self.pages = {}


class _Handler(BaseHTTPRequestHandler):
    def parse_request(self):
        if not super().parse_request():
            return False
        self.server.hits[self.command, self.path] += 1
        return True

    def do_GET(self):
        status, body = self.server.pages.get(self.path, (404, ""))
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body.encode())

    do_POST = do_GET

    def log_message(self, *args):
        pass


class _MacOSPlatform:
    platform = "darwin"

    def __getattr__(self, name):
        return getattr(sys, name)


@asynccontextmanager
async def _browser(monkeypatch, *, inert=True):
    unavailable = pytest.fail if os.environ.get("HEARTH_REQUIRE_CHROMIUM") == "1" else pytest.skip
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1" if inert else "0")
    if browser_backend.sys.platform != "darwin":
        # Let CI exercise production startup without changing Playwright's platform.
        monkeypatch.setattr(browser_backend, "sys", _MacOSPlatform())

    backend = browser_backend.PlaywrightBrowserBackend()
    try:
        try:
            error = await backend._ensure()
        except Exception as exc:
            # Skip only when Playwright or its Chromium build is missing; re-raise startup regressions.
            text = str(exc).lower()
            if not isinstance(exc, ImportError) and not any(
                marker in text for marker in ("executable doesn't exist", "please run the following command")
            ):
                raise
            unavailable(f"Chromium cannot launch: {exc}")
        if error is not None:
            if not any(text in error.lower() for text in ("not installed", "isn't installed", "requires macos")):
                pytest.fail(f"Chromium startup failed: {error}")
            unavailable(f"Chromium cannot launch: {error}")
        assert backend._inert is inert
        yield backend
    finally:
        profile_dir = backend._profile_dir
        await backend.close()
        if profile_dir is not None:
            assert not profile_dir.exists()


@pytest.fixture
def action_site():
    try:
        server = _Server("127.0.0.2")
    except OSError as exc:
        if exc.errno != errno.EADDRNOTAVAIL:
            raise
        # macOS often has only one IPv4 loopback address.
        server = _Server("127.0.0.1")
    server.pages["/actions"] = (200, _PAGE)
    server.pages["/other"] = (200, "Other page")
    # A native submit reaches the server and leaves the spy document in place.
    server.pages["/submitted"] = (204, "")
    with ExitStack() as stack:
        stack.callback(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        stack.callback(thread.join)
        stack.callback(server.shutdown)
        yield server


@pytest.fixture
def gate(tmp_path):
    gate = ApprovalGate(ApprovalsStore.open(db_path=tmp_path / "approvals.db"))
    yield gate
    gate.clear(_CHAT)


async def _open_action_page(backend, server):
    start = f"{server.url}/actions"
    begin_browser_turn(f"Open {start}")
    set_browser_session(backend)
    bind_approval_user_id(_SENDER)
    assert str(await BrowserOpenTool().execute(start)).startswith(f"Opened {start}")
    page = backend._page
    await page.wait_for_load_state("load")
    assert page.url == start
    # A native click tests page JavaScript before attaching the isolated-world observers.
    probe = page.locator("#script-probe")
    assert await probe.get_attribute("data-ran") is None
    await probe.click()
    assert await probe.get_attribute("data-ran") == (None if backend._inert else "true")
    assert server.hits == {("GET", "/actions"): 1}
    return page


async def _observe(page):
    requests, navigations = [], []
    page.on("request", lambda request: requests.append((request.method, request.url)))
    page.on("framenavigated", lambda frame: navigations.append(frame.url))

    # Chromium suppresses main-world callbacks when page JavaScript is disabled.
    cdp = await page.context.new_cdp_session(page)
    tree = await cdp.send("Page.getFrameTree")
    world = await cdp.send("Page.createIsolatedWorld", {
        "frameId": tree["frameTree"]["frame"]["id"],
        "worldName": "hearth-action-observers",
    })

    async def evaluate(expression):
        result = await cdp.send("Runtime.evaluate", {
            "expression": expression,
            "contextId": world["executionContextId"],
            "returnByValue": True,
        })
        assert "exceptionDetails" not in result, result
        return result["result"].get("value")

    async def state():
        return await evaluate("actionState()")

    await evaluate(_INSTALL_SPIES)
    return state, requests, navigations


def test_read_fragment_path_dispatches_no_dom_or_network_action(action_site, gate, monkeypatch):
    async def run():
        async with _browser(monkeypatch) as backend:
            page = await _open_action_page(backend, action_site)
            state, requests, navigations = await _observe(page)
            before = await state()
            assert before["counts"] == _NO_EVENTS
            snapshot = await backend.action_snapshot(**_FRAGMENT)
            assert snapshot is not None and not snapshot.inert_document
            assert await page.locator("#section").count() == 1

            # Chromium supplies the element facts. Production does not attest
            # inertness, so attest this fixture only to reach the read branch.
            attested = replace(snapshot, inert_document=True)
            assert classify_action(attested, "click", _FRAGMENT["target"]) == "read"

            # A fragment href can also resolve to another document via a base URL.
            cross_page = replace(attested.elements[0], navigation_url=f"{action_site.url}/other#section")
            assert classify_action(
                replace(attested, elements=(cross_page,)), "click", _FRAGMENT["target"],
            ) == "needs_confirm"
            live_snapshot = backend.action_snapshot

            async def attest_fragment(target):
                assert target == _FRAGMENT["target"]
                return replace(await live_snapshot(target), inert_document=True)

            monkeypatch.setattr(backend, "action_snapshot", attest_fragment)
            perform_action = AsyncMock(wraps=backend.perform_action)
            monkeypatch.setattr(backend, "perform_action", perform_action)
            request_approval = Mock(wraps=gate.request)
            monkeypatch.setattr(gate, "request", request_approval)
            result = await BrowserClickTool().execute_with_gate(gate, _CHAT, _FRAGMENT)

            assert result.is_error
            assert str(result) == "TOOL_ERROR: Browser action execution is not available yet. No action was run."
            request_approval.assert_not_called()
            perform_action.assert_not_called()
            assert await state() == before
            assert not navigations
            assert not requests
            assert action_site.hits == {("GET", "/actions"): 1}

            # Prove the observers can see real dispatch in this same JS-disabled page,
            # including a click that leaves the URL unchanged.
            await page.locator("#field").click()
            assert await state() == {**before, "counts": {**_NO_EVENTS, "click": 1}}
            assert not navigations and not requests

            fragment_url = f"{action_site.url}/actions#section"
            await page.locator("#jump").click()
            await page.wait_for_url(fragment_url, timeout=5000)
            await page.locator("#section[data-visited=true]").wait_for(timeout=5000)
            assert navigations == [fragment_url]
            assert (await state())["counts"] == {
                "click": 2, "hashchange": 1, "mutations": 1, "submit": 0,
            }
            assert not requests
            assert action_site.hits == {("GET", "/actions"): 1}

            # Let the native submit reach loopback for the positive control.
            await backend._context.unroute("**/*")
            submitted = f"{action_site.url}/submitted"
            async with page.expect_response(submitted, timeout=5000) as response:
                await page.locator("#send").click()
            response = await response.value
            assert response.status == 204
            assert response.request.post_data == "note=initial"
            assert (await state())["counts"] == {
                "click": 3, "hashchange": 1, "mutations": 1, "submit": 1,
            }
            assert requests == [("POST", submitted)]
            assert action_site.hits == {("GET", "/actions"): 1, ("POST", "/submitted"): 1}

    asyncio.run(run())


def test_live_actions_require_confirmation_or_refuse_before_dispatch(action_site, gate, monkeypatch):
    action_site.pages["/actions"] = (200, _PAGE + """
        <a id="handler" href="#section" onclick="throw new Error('inline click')">Handler</a>
        <a id="dead" href="#absent">Missing fragment</a>
        <a id="other" href="/other">Other page</a>
    """)
    cases = [
        (BrowserClickTool(), _FRAGMENT),
        (BrowserClickTool(), {"target": "#in-form"}),
        (BrowserClickTool(), {"target": "#handler"}),
        (BrowserClickTool(), {"target": "#dead"}),
        (BrowserClickTool(), {"target": "#other"}),
        (BrowserFillTool(), {"target": "#field", "value": "violet draft"}),
        (BrowserSubmitTool(), {"target": "#send"}),
    ]
    # The backend reports a resolved href for #dead even without a destination ID.
    attested_negatives = {"#in-form", "#handler", "#other"}

    async def run():
        async with _browser(monkeypatch) as backend:
            page = await _open_action_page(backend, action_site)
            state, requests, navigations = await _observe(page)
            before = await state()
            assert before["counts"] == _NO_EVENTS
            perform_action = AsyncMock(wraps=backend.perform_action)
            monkeypatch.setattr(backend, "perform_action", perform_action)
            try:
                for tool, args in cases:
                    begin_browser_turn(f"Open {page.url}")
                    target = args["target"]
                    snapshot = await backend.action_snapshot(target)
                    assert snapshot is not None and not snapshot.inert_document, target
                    assert classify_action(snapshot, tool.kind, target) == "needs_confirm", target
                    if target in attested_negatives:
                        attested = replace(snapshot, inert_document=True)
                        assert classify_action(attested, "click", target) == "needs_confirm", target
                    result = await tool.execute_with_gate(gate, _CHAT, args)
                    perform_action.assert_not_called()
                    if tool.kind == "submit" or snapshot.elements[0].tag == "a":
                        assert result.is_error and "on the website" in result
                        assert gate.get_pending(_CHAT) is None
                    else:
                        assert str(result).startswith("APPROVAL_REQUIRED"), (target, result)
                        assert gate.get_pending(_CHAT) is not None, target
                    assert await state() == before, target
                    assert not navigations and not requests, target
                    assert action_site.hits == {("GET", "/actions"): 1}, target
                    gate.clear(_CHAT)

                begin_browser_turn(f"Open {page.url}")
                missing = await BrowserClickTool().execute_with_gate(gate, _CHAT, {"target": "#unknown"})
                perform_action.assert_not_called()
                assert missing.is_error and str(missing) == ACTION_REFUSAL
                assert not gate.has_pending(_CHAT)
                assert await state() == before
                assert not navigations and not requests
                assert action_site.hits == {("GET", "/actions"): 1}
            finally:
                take_browser_session((_CHAT, _SENDER))

    asyncio.run(run())


def test_script_enabled_page_refuses_action_before_dispatch(action_site, gate, monkeypatch):
    async def run():
        async with _browser(monkeypatch, inert=False) as backend:
            page = await _open_action_page(backend, action_site)
            # Offer actions after launch so the existing context stays script-enabled.
            monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
            state, requests, navigations = await _observe(page)
            before = await state()
            assert before["counts"] == _NO_EVENTS
            assert await backend.action_snapshot(**_FRAGMENT) is None
            perform_action = AsyncMock(wraps=backend.perform_action)
            monkeypatch.setattr(backend, "perform_action", perform_action)
            refused = await BrowserClickTool().execute_with_gate(gate, _CHAT, _FRAGMENT)
            perform_action.assert_not_called()
            assert refused.is_error and str(refused) == ACTION_REFUSAL
            assert not gate.has_pending(_CHAT)
            assert await state() == before
            assert not navigations and not requests
            assert action_site.hits == {("GET", "/actions"): 1}

    asyncio.run(run())
