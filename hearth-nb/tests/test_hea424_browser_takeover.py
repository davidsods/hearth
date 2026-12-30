"""Browser takeover from chat to the synthetic site and back."""

import asyncio
import sys
from contextlib import nullcontext
from dataclasses import replace
from html import escape
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from urllib.parse import unquote_plus, urlsplit
from uuid import uuid4

import pytest
import yaml

from nanobot.agent.tools.registry import ToolRegistry
from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb import app, secret_redaction
from hearth_nb.browser import backend, tools
from hearth_nb.browser.runtime import restore_browser_turn
from hearth_nb.browser.route_policy import dispatch_takeover_route
from hearth_nb.browser.scope import BrowserHostScope
from hearth_nb.browser.tools import browser_tools
from hearth_nb.turn import pipeline
from hearth_nb.turn_policy import TurnRoute
from hearth_nb_dev.eval.browser_takeover_fixture import TakeoverBrowserFixture, run_browser_takeover_fixture


_DATASET = Path(__file__).resolve().parents[2] / "evals/features/hea424-browser-user-takeover.yaml"
_CASES = yaml.safe_load(_DATASET.read_text())["cases"]
_REDIRECT_CASES = yaml.safe_load(
    _DATASET.with_name("hea578-takeover-token-mask-idle.yaml").read_text()
)["cases"]


@pytest.mark.parametrize("case", _CASES + _REDIRECT_CASES, ids=[case["name"] for case in _CASES + _REDIRECT_CASES])
def test_chat_takeover(case, tmp_path, monkeypatch, caplog):
    _assert_chat_takeover(case, tmp_path, monkeypatch, caplog)


def _assert_chat_takeover(case, tmp_path, monkeypatch, caplog):
    metadata = case["metadata"]
    monkeypatch.setenv(metadata["flag"], "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    for key, value in metadata.items():
        if key.startswith("HEARTH_NB_"):
            monkeypatch.setenv(key, str(value))
    reply = asyncio.run(run_browser_takeover_fixture(
        tmp_path, case["inputs"]["prompt"], metadata["browser_takeover_eval_fixture"],
    ))
    checks = case["evaluators"][0]["HearthBehaviorCheck"]
    assert all(text in reply for text in checks["require_substrings"])
    assert all(text not in reply for text in checks.get("forbid_substrings", []))
    assert "browser.example/other" not in caplog.text


def test_hea590_partial_form_setup_stops_takeover(tmp_path, monkeypatch, caplog):
    case, _ = yaml.safe_load(
        _DATASET.with_name("hea590-takeover-isolated-world-fail-closed.yaml").read_text()
    )["cases"]
    _assert_chat_takeover(case, tmp_path, monkeypatch, caplog)


def test_in_place_sign_in_resumes_from_user_selected_page(tmp_path, monkeypatch):
    metadata = _CASES[0]["metadata"]
    for flag, value in metadata.items():
        if flag.startswith("HEARTH_NB_"):
            monkeypatch.setenv(flag, str(value))
    monkeypatch.setenv(metadata["flag"], "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    fixture = metadata["browser_takeover_eval_fixture"]
    after = fixture["resume_url"]
    pages = fixture["pages"] | {after: fixture["pages"][after] + "<p>Extra report detail. " * 500 + "</p>"}
    reply = asyncio.run(run_browser_takeover_fixture(
        tmp_path, _CASES[0]["inputs"]["prompt"],
        fixture | {"in_place_sign_in": True, "pages": pages, "tool_allowlist": ["browser_open"]},
    ))
    assert fixture["next_step"] in reply


@pytest.mark.parametrize("open_only", [False, True])
def test_hand_back_recovers_query_selected_report_without_disclosing_url(tmp_path, monkeypatch, open_only):
    metadata = _CASES[0]["metadata"]
    for flag, value in metadata.items():
        if flag.startswith("HEARTH_NB_"):
            monkeypatch.setenv(flag, str(value))
    monkeypatch.setenv(metadata["flag"], "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    fixture = metadata["browser_takeover_eval_fixture"]
    default = fixture["resume_url"]
    token = uuid4().hex
    selected = default + "?workspace=" + uuid4().hex + "&view=quarterly&token=" + token
    report = "The selected workspace has 17 open reports"
    opts = {"tool_allowlist": ["browser_open"]} if open_only else {}
    inspected = []
    registered_handlers = pipeline.registered_handlers
    run_pipeline = pipeline.run_handler_pipeline
    unexpected = Mock(side_effect=AssertionError("Unrelated handler matched during browser hand-back"))

    def resume_handlers():
        return tuple(handler if handler.name == "agent_loop" else SimpleNamespace(name=handler.name, match=unexpected)
                     for handler in registered_handlers())

    async def inspect_resume(ctx):
        if ctx.history is None and ctx.turn_route.omit_model_history:
            inspected.append(ctx.handler_notes["browser_resume_url"])
            with monkeypatch.context() as resume_patch:
                resume_patch.setattr(pipeline, "registered_handlers", resume_handlers)
                return await run_pipeline(ctx)
        return await run_pipeline(ctx)

    monkeypatch.setattr(pipeline, "run_handler_pipeline", inspect_resume)
    page = f'<p>{report}</p><p>{escape(urlsplit(selected).query)}</p><p>{token}</p><a href="{selected}">{selected}</a>'
    reply = asyncio.run(run_browser_takeover_fixture(
        tmp_path, _CASES[0]["inputs"]["prompt"], fixture | opts | {
            "resume_url": selected, "next_step": report,
            "pages": {selected: page,
                      **(fixture["pages"] | {default: "<p>Default workspace</p>"})},
        },
    ))
    assert report in reply
    assert inspected == [selected]
    unexpected.assert_not_called()


@pytest.mark.parametrize("tool,redirect", [
    ("browser_read", False), ("browser_read", True), ("browser_open", False),
    ("browser_extract", False), ("browser_find_links", False),
])
def test_hand_back_masks_query_echoes_and_preserves_selected_text(monkeypatch, tool, redirect):
    for flag in ("BROWSER", "BROWSER_ACTIONS"):
        monkeypatch.setenv(f"HEARTH_NB_{flag}_ENABLED", "1")
    monkeypatch.setattr(tools, "takeover_turn_active", lambda: True)
    query = "view=Quarterly&contact=person%40example.com&token=demo%2Btoken&CODE=ZX&api_key=demo-key&client_secret=demo-secret"
    query += "&auth=demo-auth&session=demo-session&state=demo-state&sig=demo-signature"
    url = f"https://browser.example/report?{query}"
    report = "Quarterly report for person@example.com has 17 open items"
    secrets = ("demo%2Btoken", "demo+token", "ZX", "demo-key", "demo-secret", "demo-auth",
               "demo-session", "demo-state", "demo-signature")
    text = f"{report}\n{query}\n{unquote_plus(query)}\n" + "\n".join(f"Echo: {value}" for value in secrets)
    html = (f'<pre id="report">{escape(text)}</pre>'
            f'<a href="/summary">{report} (Echo: {secrets[1]})</a>'
            f'<button id="summary">Selected view ({secrets[1]})</button>')
    scope = BrowserHostScope(user_turn_text="Open https://browser.example/report.")
    scope.note_page(url, ())
    browser = TakeoverBrowserFixture({url: html}, url)
    if redirect:
        open_url = browser.open_url

        async def redirect_to_report(*args, **kwargs):
            page = await open_url(*args, **kwargs)
            browser.page = replace(page, url="https://browser.example/report/selected")
            return browser.page

        monkeypatch.setattr(browser, "open_url", redirect_to_report)

    async def read():
        restore_browser_turn(scope, browser, [])
        if tool in {"browser_extract", "browser_find_links"}:
            await browser.open_url(url, tool="browser_open", scope=scope)
        if tool == "browser_find_links":
            return (await tools.BrowserFindLinksTool().execute(),)
        if tool == "browser_extract":
            return (await tools.BrowserExtractTool().execute(selector="#report"),)
        scope.takeover_recovery = True
        if tool == "browser_open":
            return (await tools.BrowserOpenTool().execute(url=url.split("?")[0]),)
        first_read = await tools.BrowserReadTool().execute()
        if redirect:
            assert browser.page.url == "https://browser.example/report/selected"
            return (
                first_read,
                await tools.BrowserReadTool().execute(),
                await tools.BrowserExtractTool().execute(selector="#report"),
                await tools.BrowserFindLinksTool().execute(),
            )
        return (first_read,)

    for content in asyncio.run(read()):
        assert report in content
        assert "Echo: ••••" in content
        assert query not in content and unquote_plus(query) not in content
        assert "view=Quarterly" not in content
        assert all(value not in content for value in secrets)


@pytest.mark.parametrize("allow_open", [True, False])
def test_takeover_obeys_tool_allowlist(tmp_path, monkeypatch, allow_open):
    for flag in ("BROWSER", "BROWSER_ACTIONS", "BROWSER_SIGNED_IN_PROFILE", "BROWSER_TAKEOVER"):
        monkeypatch.setenv(f"HEARTH_NB_{flag}_ENABLED", "1")
    url = "https://browser.example/account"
    html = "<h1>Choose a workspace</h1>" if allow_open else '<h1>Sign in to continue</h1><input type="password">'
    browser = TakeoverBrowserFixture({url: html}, "https://browser.example/dashboard")
    monkeypatch.setattr(backend, "_TEST_BACKEND", browser)
    responses = [LLMResponse(None, [ToolCallRequest("open", "browser_open", {"url": url})], finish_reason="tool_calls")]
    if allow_open:
        responses.append(LLMResponse(None, [ToolCallRequest("pause", "browser_request_takeover", {})],
                                     finish_reason="tool_calls"))
    responses.append(LLMResponse("A workspace choice is needed."))
    provider = AsyncMock(side_effect=responses)
    monkeypatch.setattr(app.HearthOllamaProvider, "chat", provider)
    monkeypatch.setattr(app.HearthOllamaProvider, "chat_stream", provider)
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", Mock())
    settings = app.HearthSettings("http://127.0.0.1:1/v1", "fixture", 4096, "", "5m", False, None, tmp_path)
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    registry = ToolRegistry()
    for tool in browser_tools():
        if tool.name == "browser_open":
            registry.register(tool)
    # A caller-provided registry can contain tools outside the route's allowlist.
    allowed = {"browser_open"} if allow_open else {"browser_read", "browser_request_takeover"}
    reply = asyncio.run(app.chat(f"Open {url} in your browser.", settings=settings, registry=registry,
                                 turn_route=TurnRoute(tool_allowlist=frozenset(allowed))))
    assert 'Reply "done, continue"' not in reply
    assert browser.events == [("open", url), ("close",)]
    for provider_call in provider.await_args_list:
        assert all(tool["function"]["name"] != "browser_request_takeover"
                   for tool in provider_call.kwargs["tools"])


def _takeover_cdp():
    async def send(method, params=None):
        return {
            "Browser.getWindowForTarget": {"windowId": 1},
            "Page.getFrameTree": {"frameTree": {"frame": {"id": "main"}}},
            "Page.addScriptToEvaluateOnNewDocument": {"identifier": "form-script"},
        }.get(method, {})

    return SimpleNamespace(send=AsyncMock(side_effect=send), on=Mock(), remove_listener=Mock(), detach=AsyncMock())


def test_native_handoff_keeps_routes_and_restores_inert_mode(monkeypatch):
    start = "https://takeover.example/login"
    after = "https://takeover.example/dashboard"

    async def exercise():
        session = backend.PlaywrightBrowserBackend(signed_in=True, takeover=True)
        requested = "https://takeover.example/account"
        scope = BrowserHostScope(user_turn_text=f"Open {requested}.")
        scope.note_page(requested, ())
        cdp = _takeover_cdp()
        page = SimpleNamespace(url=requested, bring_to_front=AsyncMock(), goto=AsyncMock(), on=Mock(),
                               content=AsyncMock(return_value="<h1>Selected report</h1>"),
                               evaluate=AsyncMock(side_effect=["Selected report", []]), title=AsyncMock(return_value="Report"))
        context = SimpleNamespace(route=AsyncMock(), route_web_socket=AsyncMock(), unroute_all=AsyncMock(),
                                  new_page=AsyncMock(return_value=page),
                                  new_cdp_session=AsyncMock(return_value=cdp))
        session._context = context
        session._inert = True
        assert await session._new_primary_page() is page
        assert cdp.send.await_args_list[0].args == ("Emulation.setScriptExecutionDisabled", {"value": True})
        monkeypatch.setattr(session, "_ensure_primary_page", AsyncMock(return_value=None))
        automated, manual = AsyncMock(), AsyncMock()
        monkeypatch.setattr(backend, "dispatch_browser_route", automated)
        monkeypatch.setattr(backend, "dispatch_takeover_route", manual)
        await session._install_route_policy()
        route = context.route.await_args.args[1]
        socket_handler = context.route_web_socket.await_args.args[1]
        socket = SimpleNamespace(close=AsyncMock())
        await route("route", "request")
        automated.assert_awaited_once()
        assert automated.await_args.kwargs["block_scripts"]
        await socket_handler(socket)
        socket.close.assert_awaited_once()

        async def goto(url, **_):
            await route("route", "request")
            page.url = url

        page.goto.side_effect = goto
        assert await session.start_takeover(start, scope)
        assert session.manual_control
        context.unroute_all.assert_not_awaited()
        assert manual.await_args.kwargs["entry_url"] == start
        assert manual.await_args.kwargs["origin"] == "takeover.example"
        page.bring_to_front.assert_awaited_once()
        assert cdp.send.await_args_list[-3].args == ("Emulation.setScriptExecutionDisabled", {"value": False})
        assert cdp.send.await_args.args == (
            "Browser.setWindowBounds", {"windowId": 1, "bounds": {"windowState": "normal"}},
        )
        assert (await session.open_url(after, tool="browser_open", scope=scope)).startswith("TOOL_ERROR:")
        assert page.goto.await_args_list == [
            call(url, wait_until="commit", timeout=backend._NAV_TIMEOUT_MS) for url in ("about:blank", start)
        ]
        assert await session.finish_takeover() == ""  # Successful in-place sign-in still has a login URL.
        page.url = "https://sign-in.example/oauth"
        assert await session.finish_takeover() == ""
        assert session.manual_control
        selected = after + "?workspace=" + uuid4().hex + "&view=reports#report"
        page.url = selected
        assert await session.finish_takeover() == selected
        assert page.url == selected
        assert not session.manual_control
        assert not manual.await_args.kwargs["active"]()
        await route("route", "request")
        assert automated.await_count == 3
        context.route.assert_awaited_once()
        context.route_web_socket.assert_awaited_once()
        assert session._page is page
        script_modes = [entry.args[1]["value"] for entry in cdp.send.await_args_list
                        if entry.args[0] == "Emulation.setScriptExecutionDisabled"]
        assert script_modes[-2:] == [False, True]
        assert cdp.send.await_args.args == (
            "Browser.setWindowBounds", {"windowId": 1, "bounds": {"windowState": "minimized"}},
        )
        assert session._page_cdp is cdp
        cdp.detach.assert_not_awaited()

        scope.note_page(selected, ())
        state = await session.open_url(selected, tool="browser_open", scope=scope)
        assert isinstance(state, backend.BrowserPageState) and state.url == selected and state.text == "Selected report"
        assert page.goto.await_count == 2

        prior_route_active = manual.await_args.kwargs["active"]
        scope.note_page(requested, ())
        page.url = requested
        assert await session.start_takeover(start, scope)
        context.new_cdp_session.assert_awaited_once_with(page)
        cdp.detach.assert_not_awaited()
        assert not prior_route_active()

        event, close_handler = page.on.call_args.args
        assert event == "close"
        close_handler(page)
        assert session._page_cdp is None
        cdp.detach.assert_not_awaited()  # Target closure detaches it in Chromium.

    asyncio.run(exercise())


@pytest.mark.parametrize("url,method,entry,location,allowed_target", [
    ("https://takeover.example/login", "GET", True, None, None),
    ("https://takeover.example/login", "GET", False, None, None),
    ("https://takeover.example/login", "HEAD", True, None, False),
    ("https://takeover.example/login", "HEAD", False, None, False),
    ("https://takeover.example/login", "POST", True, None, False),
    ("https://takeover.example/login", "POST", False, None, False),
    ("https://takeover.example/login", "GET", True, "/dashboard", "https://takeover.example/dashboard"),
    ("https://takeover.example/login", "GET", False, "/dashboard", "https://takeover.example/dashboard"),
    ("https://takeover.example/login?state=1", "GET", False, "/page/1", "https://takeover.example/page/1"),
    ("https://takeover.example/login", "GET", True, "https://other.example/", False),
    ("https://takeover.example/login", "GET", True, "http://takeover.example/dashboard", False),
    ("https://takeover.example/login", "GET", False, "https://other.example/", False),
    ("https://takeover.example/login", "GET", False, "http://takeover.example/", False),
    ("http://takeover.example/login", "GET", False, None, False),
    ("https://unapproved.example/login", "GET", False, None, False),
    ("https://takeover.example:8443/login", "GET", False, None, False),
    ("https://takeover.example/other", "GET", True, None, False),
])
def test_takeover_egress_policy(url, method, entry, location, allowed_target):
    page = SimpleNamespace()
    page.main_frame = SimpleNamespace(page=page)
    request = SimpleNamespace(url=url, method=method, frame=page.main_frame, resource_type="document",
                              is_navigation_request=lambda: True)
    response = SimpleNamespace(status=303 if location else 200, headers={"location": location} if location else {},
                               dispose=AsyncMock())
    route = SimpleNamespace(fetch=AsyncMock(return_value=response), abort=AsyncMock(), fulfill=AsyncMock())
    redirects = []
    asyncio.run(dispatch_takeover_route(
        route, request, page=page, origin="takeover.example", active=lambda: True,
        entry_url="https://takeover.example/login" if entry else "",
        record_redirect=lambda req, target: redirects.append((req, target)),
    ))
    if allowed_target is False:
        route.abort.assert_awaited_once_with("blockedbyclient")
        route.fulfill.assert_not_awaited()
        if location is None:
            route.fetch.assert_not_awaited()
            return
    elif allowed_target:
        if entry:
            assert redirects == [(request, allowed_target)]
            route.fulfill.assert_awaited_once_with(status=200, content_type="text/html", body="")
        else:
            route.fulfill.assert_awaited_once_with(status=200, headers={"refresh": f"0; url={allowed_target}"})
        report = f"Opened {allowed_target} with 1 report"
        assert secret_redaction.redact_secrets(report) == report
        assert secret_redaction.redact_reply(report) == report
    else:
        route.fulfill.assert_awaited_once()
        assert route.fulfill.await_args.kwargs["response"] is response
        assert route.fulfill.await_args.kwargs["headers"]["content-security-policy"] == (
            "connect-src 'none'; worker-src 'none'"
        )
    route.fetch.assert_awaited_once_with(max_redirects=0, timeout=25_000)
    response.dispose.assert_awaited_once()


def test_takeover_path_redaction_keeps_recent_credentials(monkeypatch):
    monkeypatch.setattr(secret_redaction, "_MAX_URL_PATH_SECRETS", 2)
    for value in ("synthetic:recent", "synthetic:older", "synthetic:recent", "synthetic:newest"):
        secret_redaction.register_url_path_secret(value)

    assert secret_redaction.redact_reply("synthetic:recent synthetic%3anewest synthetic:older") == (
        "<REDACTED> <REDACTED> synthetic:older"
    )


@pytest.mark.parametrize("resource_type", ["eventsource", "media", "websocket", "other", "fetch", "xhr", "image"])
@pytest.mark.parametrize("entry_url", ["", "https://takeover.example/login"], ids=["manual", "entry"])
def test_takeover_keeps_read_only_get_resource_filter(resource_type, entry_url):
    page = SimpleNamespace()
    page.main_frame = SimpleNamespace(page=page)
    request = SimpleNamespace(url="https://takeover.example/resource", method="GET", frame=page.main_frame,
                              resource_type=resource_type, is_navigation_request=lambda: False)
    response = SimpleNamespace(status=200, headers={}, dispose=AsyncMock())
    route = SimpleNamespace(fetch=AsyncMock(return_value=response), abort=AsyncMock(), fulfill=AsyncMock())
    asyncio.run(dispatch_takeover_route(
        route, request, page=page, origin="takeover.example", entry_url=entry_url,
        record_redirect=lambda *_: pytest.fail("unexpected redirect"), active=lambda: True,
    ))
    if resource_type == "image":
        route.abort.assert_not_awaited()
        route.fetch.assert_awaited_once()
        route.fulfill.assert_awaited_once()
    else:
        route.abort.assert_awaited_once_with("blockedbyclient")
        route.fetch.assert_not_awaited()
        route.fulfill.assert_not_awaited()


@pytest.mark.parametrize("loop", [False, True])
def test_takeover_entry_follows_only_bounded_routed_get_redirects(monkeypatch, loop):
    origin = "https://takeover.example"
    start = origin + "/account"
    auth = origin + "/auth"
    login = origin + "/login"

    async def exercise():
        session = backend.PlaywrightBrowserBackend(signed_in=True, takeover=True)
        scope = BrowserHostScope(user_turn_text=f"Open {start}.")
        cdp = _takeover_cdp()
        page = SimpleNamespace(url=start, bring_to_front=AsyncMock())
        page.main_frame = SimpleNamespace(page=page, parent_frame=None)
        context = SimpleNamespace(route=AsyncMock(), route_web_socket=AsyncMock(), close=AsyncMock())
        session._context, session._page, session._page_cdp = context, page, cdp
        monkeypatch.setattr(session, "_ensure_primary_page", AsyncMock(return_value=None))
        await session._install_route_policy()
        route_handler = context.route.await_args.args[1]
        fetched = []

        async def goto(url, **_):
            page.url = url
            if url == "about:blank":
                return None
            request = Mock(url=url, method="GET", frame=page.main_frame, resource_type="document",
                           is_navigation_request=lambda: True)
            location = f"/hop-{len(fetched)}" if loop else {start: "/auth", auth: "/login"}.get(url)
            response = SimpleNamespace(status=307 if location else 200, headers={"location": location} if location else {},
                                       dispose=AsyncMock())

            async def fetch(**kwargs):
                assert kwargs["max_redirects"] == 0
                fetched.append(url)
                return response

            route = SimpleNamespace(fetch=fetch, abort=AsyncMock(), fulfill=AsyncMock())
            await route_handler(route, request)
            route.abort.assert_not_awaited()
            route.fulfill.assert_awaited_once()
            return SimpleNamespace(request=request)

        page.goto = goto
        if loop:
            with pytest.raises(RuntimeError, match="Too many browser handoff redirects"):
                await session.start_takeover(start, scope)
            assert len(fetched) == backend.MAX_REDIRECT_HOPS + 1
            page.bring_to_front.assert_not_awaited()
            context.close.assert_awaited_once()
            assert not session.manual_control
        else:
            assert await session.start_takeover(start, scope)
            assert fetched == [start, auth, login]
            assert page.url == login
            page.bring_to_front.assert_awaited_once()

    asyncio.run(exercise())


@pytest.mark.skipif(sys.platform != "darwin", reason="Takeover uses Hearth's macOS profile")
def test_headed_browser_keeps_tab_and_returns_to_inert_reading(tmp_path, monkeypatch, caplog):
    pytest.importorskip("playwright")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    monkeypatch.setattr(backend, "lock_signed_in_profile", lambda: nullcontext(tmp_path))
    monkeypatch.delenv("HEARTH_NB_EGRESS_PROXY_PORT", raising=False)
    start = "https://takeover.example/login"
    after = "https://takeover.example/dashboard"
    login = """<link rel="icon" href="data:,"><h1>Sign in to continue</h1>
    <input id="pw" name="pw" type="password">
    <input id="otp" name="otp" autocomplete="one-time-code">
    <a href="/dashboard">Dashboard</a>"""
    dashboard = """<link rel="icon" href="data:,"><h1>Fixture dashboard</h1><button id="probe"
    onclick="document.body.append('ProbeScript ran')">Probe</button>
    <script>document.body.append('Load script ran')</script>"""
    password, code = uuid4().hex, uuid4().hex
    requests = []

    async def serve(route, request, **_):
        if request.url == "about:blank":
            await route.continue_()
            return
        requests.append(request.url)
        pages = {start: login, after: dashboard}
        await route.fulfill(status=200 if request.url in pages else 404, content_type="text/html",
                            body=pages.get(request.url, ""))

    async def serve_manual(route, request, **policy):
        async def fetch(**_):
            requests.append(request.url)
            assert request.method == "GET"
            body = {start: login, after: dashboard}[request.url]
            return SimpleNamespace(status=200, body=body, headers={"content-type": "text/html"}, dispose=AsyncMock())

        async def fulfill(*, response, headers):
            await route.fulfill(status=response.status, body=response.body, headers=headers)

        fixture_route = SimpleNamespace(fetch=fetch, fulfill=fulfill, abort=route.abort)
        await dispatch_takeover_route(fixture_route, request, **policy)

    async def exercise():
        session = backend.PlaywrightBrowserBackend(signed_in=True, takeover=True)
        scope = BrowserHostScope(user_turn_text=f"Open {start}.")
        monkeypatch.setattr(backend, "dispatch_browser_route", serve)
        monkeypatch.setattr(backend, "dispatch_takeover_route", serve_manual)
        try:
            assert await session._ensure() is None
            primary = session._page
            assert isinstance(await session.open_url(start, tool="browser_open", scope=scope), backend.BrowserPageState)
            assert await session.start_takeover(start, scope)
            assert session._page is primary and primary.url == start
            await primary.locator("#pw").fill(password)
            await primary.locator("#otp").fill(code)
            assert (await session.open_url(after, tool="browser_open", scope=scope)).startswith("TOOL_ERROR:")
            assert requests == [start, start]
            assert primary.url == start and await session.finish_takeover() == ""
            await primary.get_by_role("link", name="Dashboard").click()
            await primary.wait_for_url(after)
            assert "Load script ran" in await primary.inner_text("body")
            assert await session.finish_takeover() == after
            assert primary.url == after
            scope.note_page(after, ())
            page = await session.open_url(after, tool="browser_open", scope=scope)
            assert "Fixture dashboard" in page.text
            assert "Load script ran" in page.text
            assert session._page is primary and requests == [start, start, after]
            await primary.locator("#probe").click()
            text = await primary.inner_text("body")
            assert "ProbeScript ran" not in text and "Load script ran" in text
            assert password not in repr(page) and code not in repr(page)
        finally:
            await session.close()

    asyncio.run(exercise())
    assert password not in caplog.text and code not in caplog.text
