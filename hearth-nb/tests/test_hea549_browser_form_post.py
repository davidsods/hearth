"""Synthetic browser take-over submissions. No site or model network calls."""

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest

from hearth_nb.browser import backend
from hearth_nb.browser.form_post import TakeoverFormPost
from hearth_nb.browser.route_policy import dispatch_takeover_route
from hearth_nb.browser.scope import BrowserHostScope


_SITE = "https://takeover.example"
_FORM = """<form id="login" action="/session?flow=fixture" method="post" target="">
  <input id="account" name="account" required><button id="signin" name="intent" value="login">Sign in</button>
</form><label for="signin" id="label">Sign in by label</label>"""


@pytest.mark.parametrize("scenario", [
    "click", "label", "enter", "space", "base-blank", "base-named", "explicit-self", "prevented", "invalid", "csp-blocked",
    "unrelated-click", "unrelated-typing", "scripted-click", "scripted-label", "replacement", "navigate-prevented",
    "submitter-target", "redirect-303", "redirect-307", "discarded-marker", "backend-wiring",
    "formdata-deletes-field", "formdata-replaces-value", "empty-body", "file-upload-blocked", "iframe-post",
])
def test_native_form_post_in_chromium(scenario, monkeypatch):
    playwright = pytest.importorskip("playwright.async_api")

    async def exercise():
        async with playwright.async_playwright() as driver:
            if not Path(driver.chromium.executable_path).exists():
                if os.environ.get("HEARTH_REQUIRE_CHROMIUM") == "1":
                    pytest.fail("Playwright Chromium is not installed")
                pytest.skip("Playwright Chromium is not installed")
            # Use a single process for this synthetic test on sandboxed macOS.
            args = ["--single-process", "--no-zygote"] if sys.platform == "darwin" else []
            browser = await driver.chromium.launch(args=args)
            try:
                await submit_fixture(browser)
            finally:
                await browser.close()

    async def submit_fixture(browser):
        context = await browser.new_context(service_workers="block")
        page = await context.new_page()
        page.set_default_timeout(4000)
        cdp = await context.new_cdp_session(page)
        upstream = []
        attempted = []
        post_blocked = asyncio.Event()
        marker_exposures = []

        def check_console(message):
            if message.text == "fixture marker exposed":
                marker_exposures.append(True)

        page.on("console", check_console)
        headers = {"content-type": "text/html"}
        form = _FORM
        if scenario == "base-blank":
            form = '<base target="_blank">' + form
        if scenario == "base-named":
            form = '<base target="child"><iframe name="child" src="/frame"></iframe>' + form
        if scenario == "explicit-self":
            form = '<base target="_blank">' + form.replace('target=""', 'target="_self"')
        if scenario == "submitter-target":
            form = form.replace('id="signin"', 'id="signin" formtarget="_blank"')
        if scenario == "csp-blocked":
            headers["content-security-policy"] = "form-action 'none'"
        if scenario == "file-upload-blocked":
            form = form.replace('method="post"', 'method="post" enctype="multipart/form-data"')
            form = form.replace("</form>", '<input type="file" name="synthetic-file"></form>')
        if scenario == "iframe-post":
            form += """<iframe id="child" srcdoc='<form action="/session?flow=fixture" target="_top"
                method="post"><input name="scripted" value="child"></form>'></iframe>"""
        fixture = form + """
<input id="unrelated"><button id="other" type="button">Unrelated</button>
<script>
  const login = document.querySelector('#login');
  const inspect = url => { if (url.includes('__hearth_post_')) console.log('fixture marker exposed'); };
  navigation.addEventListener('navigate', e => inspect(e.destination.url));
  document.addEventListener('securitypolicyviolation', e => inspect(e.blockedURI));
  document.querySelector('#other').onclick = () => {
    const url = '/session?flow=fixture';
    fetch(url, {method:'POST', body:'script=fetch'}).catch(() => {});
    const xhr = new XMLHttpRequest();
    xhr.open('POST', url); xhr.send('script=xhr');
    login.requestSubmit(document.querySelector('#signin'));
  };
  document.querySelector('#unrelated').oninput = () => login.submit();
</script>"""

        async def handle(route, request, **policy):
            attempted.append((request.method, request.resource_type, request.url))
            if scenario == "discarded-marker" and "__hearth_post_" in request.url:
                # Simulate a browser-side rejection before the admission hook sees the request.
                await route.fulfill(status=204)
                post_blocked.set()
                return

            async def fetch(*, url=request.url, max_redirects, timeout):
                assert max_redirects == 0 and timeout == 25_000
                assert "__hearth_post_" not in url
                upstream.append((request.method, url, request.post_data_buffer if request.method == "POST" else None))
                path = urlsplit(url).path
                if request.method == "POST" and scenario in {"redirect-303", "redirect-307"}:
                    return SimpleNamespace(status=int(scenario[-3:]), headers={"location": "/dashboard"},
                                           body="", dispose=AsyncMock())
                body = fixture if path == "/login" else "<p>Signed in</p>"
                return SimpleNamespace(status=200, body=body, headers=headers.copy(), dispose=AsyncMock())

            async def fulfill(*, response=None, **kwargs):
                if response is not None:
                    await route.fulfill(status=response.status, body=response.body, **kwargs)
                else:
                    await route.fulfill(**kwargs)

            async def abort(reason):
                await route.abort(reason)
                if request.method == "POST":
                    post_blocked.set()

            adapter = SimpleNamespace(fetch=fetch, fulfill=fulfill, abort=abort)
            if not policy:
                policy = dict(page=page, origin="takeover.example", entry_url="", active=lambda: True,
                              record_redirect=lambda *_: pytest.fail("Unexpected entry redirect"),
                              consume_form_post=approval.consume)
            await dispatch_takeover_route(adapter, request, **policy)

        if scenario == "backend-wiring":
            session = backend.PlaywrightBrowserBackend(signed_in=True, takeover=True)
            session._context, session._page, session._page_cdp = context, page, cdp
            monkeypatch.setattr(session, "_set_window_state", AsyncMock())
            monkeypatch.setattr(backend, "dispatch_takeover_route", handle)
            scope = BrowserHostScope(user_turn_text=f"Open {_SITE}/login")
            assert await session.start_takeover(_SITE + "/login", scope)
            approval = session._manual_form_post
            assert approval is not None
        else:
            approval = TakeoverFormPost(cdp)
            await approval.install()
            await context.route("**/*", handle)
            await page.goto(_SITE + "/login")
        if scenario == "prevented":
            await page.locator("#login").evaluate("form => form.addEventListener('submit', e => e.preventDefault(), {once: true})")
        if scenario == "replacement":
            await page.evaluate("""navigation.addEventListener('navigate', e => {
                if (e.userInitiated && e.formData) document.querySelector('#login').submit();
            })""")
        if scenario == "navigate-prevented":
            await page.evaluate("navigation.addEventListener('navigate', e => e.preventDefault(), {once: true})")
        if scenario == "formdata-deletes-field":
            await page.evaluate("document.querySelector('#login').addEventListener('formdata', e => e.formData.delete('account'))")
        if scenario == "formdata-replaces-value":
            await page.evaluate("""document.querySelector('#login').addEventListener(
                'formdata', e => e.formData.set('account', 'synthetic-replacement'))""")
        if scenario == "empty-body":
            await page.evaluate("""document.querySelector('#login').addEventListener(
                'formdata', e => { e.formData.delete('account'); e.formData.delete('intent'); })""")
        if scenario != "invalid":
            await page.locator("#account").fill("synthetic-account")
        if scenario == "unrelated-typing":
            await page.locator("#unrelated").press("A")
        elif scenario == "unrelated-click":
            await page.locator("#other").click(no_wait_after=True)
        elif scenario in {"scripted-click", "scripted-label"}:
            control = "signin" if scenario == "scripted-click" else "label"
            await page.evaluate("id => setTimeout(() => document.getElementById(id).click(), 0)", control)
        elif scenario == "enter":
            await page.locator("#account").press("Enter")
        elif scenario == "space":
            await page.locator("#signin").press("Space")
        elif scenario == "label":
            await page.locator("#label").click(no_wait_after=True)
        elif scenario == "iframe-post":
            await page.evaluate("document.querySelector('#child').contentDocument.forms[0].submit()")
        else:
            await page.locator("#signin").click(no_wait_after=True)

        success = {"click", "label", "enter", "space", "explicit-self", "redirect-303", "redirect-307",
                   "backend-wiring", "formdata-deletes-field", "formdata-replaces-value"}
        if scenario in success:
            if scenario == "redirect-303":
                await page.wait_for_url(_SITE + "/dashboard")
                assert ("GET", _SITE + "/dashboard", None) in upstream
            elif scenario == "redirect-307":
                await asyncio.wait_for(post_blocked.wait(), 4)
                assert not any(url.endswith("/dashboard") for _, url, _ in upstream)
            else:
                await page.wait_for_url(_SITE + "/session?flow=fixture")
                assert "Signed in" in await page.inner_text("body")
            [(method, url, body)] = [request for request in upstream if request[0] == "POST"]
            assert (method, url) == ("POST", _SITE + "/session?flow=fixture")
            expected = {
                "formdata-deletes-field": b"intent=login",
                "formdata-replaces-value": b"account=synthetic-replacement&intent=login",
            }
            assert body == expected.get(scenario, b"account=synthetic-account&intent=login")
            [marked] = [url for method, _, url in attempted if method == "POST"]
            assert "__hearth_post_" in marked
            assert approval.consume(marked, len(body)) is None
        else:
            await page.wait_for_timeout(100)
            if scenario in {"discarded-marker", "empty-body", "file-upload-blocked", "iframe-post", "replacement"}:
                await asyncio.wait_for(post_blocked.wait(), 4)
            if scenario in {"base-blank", "base-named", "prevented", "invalid", "navigate-prevented",
                            "submitter-target", "discarded-marker"}:
                # Repeat a form POST to the exact endpoint in the same document after the first attempt.
                await page.evaluate("document.querySelector('#login').target = '_self'; document.querySelector('#login').submit()")
                await page.wait_for_timeout(100)
            assert not any(method == "POST" for method, _, _ in upstream)
            marked_urls = [url for _, _, url in attempted if "__hearth_post_" in url]
            if scenario == "discarded-marker":
                [marked] = marked_urls
                assert approval.consume(marked, len(b"account=synthetic-account&intent=login")) is None
            else:
                assert not marked_urls
        assert not marker_exposures
        if scenario == "backend-wiring":
            assert await session.finish_takeover() == _SITE + "/session?flow=fixture"
            assert session._manual_form_post is None
        else:
            await approval.close()

    asyncio.run(exercise())
