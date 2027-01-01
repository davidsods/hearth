"""Exercise the chat handoff with a synthetic browser and a scripted local provider."""

import asyncio
import inspect
import json
import logging
from contextlib import ExitStack
from dataclasses import replace
from io import StringIO
from os import environ
from pathlib import Path
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb import app, tracing
from hearth_nb.browser.backend import FakeBrowserBackend, PlaywrightBrowserBackend
from hearth_nb.browser.profile import lock_signed_in_profile
from hearth_nb.browser.route_policy import dispatch_takeover_route
from hearth_nb.browser.scope import navigation_url
from hearth_nb.browser.takeover import handle_takeover_reply
from hearth_nb.channels.telegram import _SecretLogFilter
from hearth_nb.flags import nb_browser_takeover_enabled
from hearth_nb.integrity_hook import classify_tool_result
from hearth_nb.intent_router import TurnIntent, build_turn_route
from hearth_nb.settings import get_settings


class TakeoverBrowserFixture(FakeBrowserBackend):
    def __init__(self, pages: dict[str, str], resume_url: str, *, post_blocks: int = 0) -> None:
        super().__init__(fixtures=pages, post_blocks=post_blocks)
        self.resume_url = resume_url
        self.manual_control = False
        self.events = []
        self.manual_inputs = ()
        self.redirects = {}

    async def follow_redirect(self, phase):
        redirect = self.redirects.get(phase)
        if redirect is None:
            return None
        source, location, expected = redirect
        page = SimpleNamespace()
        page.main_frame = SimpleNamespace(page=page)
        request = SimpleNamespace(
            frame=page.main_frame, url=source, method="GET", resource_type="document",
            is_navigation_request=lambda: True,
        )
        response = SimpleNamespace(status=303, headers={"location": location}, dispose=AsyncMock())
        route = SimpleNamespace(fetch=AsyncMock(return_value=response), abort=AsyncMock(), fulfill=AsyncMock())
        entry_targets = []
        await dispatch_takeover_route(
            route, request, page=page, origin=urlsplit(source).netloc,
            entry_url=navigation_url(source) if phase == "entry" else "", active=lambda: self.manual_control,
            record_redirect=lambda _, target: entry_targets.append(target),
        )
        route.abort.assert_not_awaited()
        if phase == "entry":
            target, = entry_targets
        else:
            target = route.fulfill.await_args.kwargs["headers"]["refresh"].removeprefix("0; url=")
        assert target == expected
        return target

    async def open_url(self, url, *, tool, scope):
        assert not self.manual_control
        self.events.append(("open", url))
        return await super().open_url(url, tool=tool, scope=scope)

    async def start_takeover(self, url, scope):
        self.manual_control = True
        self.page = None
        self.events.append(("foreground", url))
        await self.follow_redirect("entry")
        return True

    async def finish_takeover(self):
        assert self.manual_control
        if not self.resume_url:
            return ""
        self.resume_url = await self.follow_redirect("manual") or self.resume_url
        self.events.append(("hand back", self.resume_url))
        self.manual_control = False
        self.manual_inputs = ()
        return self.resume_url

    async def close(self):
        self.manual_control = False
        self.events.append(("close",))
        await super().close()


class _PartialFormSetup:
    """Playwright edge for an already open, synthetic signed-in context."""

    error = "Synthetic Chromium error with private form details"

    def __init__(self, start):
        self.browser = PlaywrightBrowserBackend(signed_in=True, takeover=True)
        self.cdp = SimpleNamespace(send=AsyncMock(side_effect=self.send), on=Mock(), remove_listener=Mock())
        self.page = SimpleNamespace(
            url="about:blank", on=Mock(), goto=AsyncMock(side_effect=self.goto), bring_to_front=AsyncMock(),
        )
        self.page.main_frame = SimpleNamespace(page=self.page)
        self.post = SimpleNamespace(fetch=AsyncMock(), continue_=AsyncMock(), abort=AsyncMock(), fulfill=AsyncMock())
        self.request = SimpleNamespace(
            url=start, method="POST", resource_type="document", frame=self.page.main_frame,
            is_navigation_request=lambda: True,
        )
        self.context = SimpleNamespace(
            route=AsyncMock(), route_web_socket=AsyncMock(), new_page=AsyncMock(return_value=self.page),
            new_cdp_session=AsyncMock(return_value=self.cdp), close=AsyncMock(side_effect=self.close),
        )
        self.browser._context = self.context
        self.manual_at_close = None

    async def goto(self, url, **_):
        self.page.url = url
        return SimpleNamespace(status=401)

    async def send(self, command, params=None):
        if command == "Browser.getWindowForTarget":
            return {"windowId": 1}
        if command == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "main"}}}
        if command == "Page.addScriptToEvaluateOnNewDocument":
            return {"identifier": "form-script"}
        if command == "Fetch.enable":
            raise RuntimeError(self.error)
        return {}

    async def close(self):
        # A POST already queued at Chromium's route boundary must stay local during shutdown.
        self.manual_at_close = self.browser.manual_control
        _, route_request = self.context.route.await_args.args
        await route_request(self.post, self.request)

    def assert_stopped(self):
        commands = [entry.args[0] for entry in self.cdp.send.await_args_list]
        assert commands.index("Runtime.addBinding") < commands.index("Page.addScriptToEvaluateOnNewDocument")
        assert commands.index("Page.addScriptToEvaluateOnNewDocument") < commands.index("Fetch.enable")
        assert call("Emulation.setScriptExecutionDisabled", {"value": False}) not in self.cdp.send.await_args_list
        assert call("Browser.setWindowBounds", {"windowId": 1, "bounds": {"windowState": "normal"}}) not in (
            self.cdp.send.await_args_list
        )
        visits = [entry.args[0] for entry in self.page.goto.await_args_list]
        assert visits == [self.request.url, "about:blank"], visits
        self.page.bring_to_front.assert_not_awaited()
        self.context.close.assert_awaited_once()
        assert self.manual_at_close is False
        assert not self.browser.manual_control
        self.post.fetch.assert_not_awaited()
        self.post.continue_.assert_not_awaited()
        assert self.post.abort.await_count or self.post.fulfill.await_args.kwargs["status"] == 403


async def run_browser_takeover_fixture(data_dir: Path, prompt: str, fixture: dict) -> str:
    if fixture.get("resume_checkpoint"):
        return await _exercise_inspection_checkpoint(data_dir, prompt, fixture)
    if fixture.get("idle_timeout"):
        # Keep the eval runner's own timeout on its real clock.
        return await asyncio.to_thread(lambda: asyncio.run(_run_takeover_fixture(data_dir, prompt, fixture)))
    return await _run_takeover_fixture(data_dir, prompt, fixture)


async def _exercise_inspection_checkpoint(data_dir, prompt, fixture):
    from hearth_nb.browser.backend import reset_browser_backend_for_tests, set_browser_backend_for_tests

    scenario = fixture.get("checkpoint_scenario", "match")
    start = fixture["start_url"]
    pages = fixture["pages"]
    if scenario == "unsafe":
        prompt = prompt.replace(start, start + "?ref=CANARY-private-query")
        start += "?ref=CANARY-private-query"
    browser = TakeoverBrowserFixture(pages, "")
    settings = app.HearthSettings(
        "http://127.0.0.1:1/v1", "fixture", 4096, "", "5m", False, None, data_dir,
        intent_router_mode="deterministic",
    )
    live_model = "checkpoint_scenario" not in fixture and environ.get("HEARTH_BROWSER_RESUME_EVAL_LIVE_MODEL") == "1"
    if live_model:
        local = app.load_settings()
        settings = replace(settings, ollama_base_url=local.ollama_base_url, ollama_model=local.ollama_model,
                           ollama_num_ctx=local.ollama_num_ctx)
    opts = dict(settings=settings, chat_id="form-inspection", user_id="fixture-owner", trace_channel="hearth-nb")
    responses = [
        LLMResponse(None, [ToolCallRequest("open", "browser_open", {"url": start})], finish_reason="tool_calls"),
        LLMResponse(None, [ToolCallRequest("pause", "browser_request_takeover", {})], finish_reason="tool_calls"),
        LLMResponse("No saved form inspection was used."),
    ]

    async def chat(message, **overrides):
        return await app.chat(message, **(opts | overrides))

    with ExitStack() as stack:
        if not live_model:
            provider = AsyncMock(side_effect=responses)
            stack.enter_context(patch.object(app.HearthOllamaProvider, "chat", provider))
            stack.enter_context(patch.object(app.HearthOllamaProvider, "chat_stream", provider))
        stack.enter_context(patch("nanobot.utils.token_encoding.warmup_token_encoding"))
        try:
            set_browser_backend_for_tests(browser)
            if scenario == "approval":
                from hearth_nb.approvals import ImpactTag
                from hearth_nb.channels.telegram_approvals import approval_gate_for

                gate = approval_gate_for(settings)
                gate.request(opts["chat_id"], action_type="fixture", impact=ImpactTag.OUTBOUND,
                             summary="CANARY-private-approval", user_id=opts["user_id"])
                assert gate.has_pending(opts["chat_id"])
            paused = await chat(prompt)
            if scenario == "approval":
                assert not browser.events and "explicit yes or no" in paused
            else:
                assert ("open", start) in browser.events, paused
            records = list((data_dir / "browser-checkpoints").glob("*.json"))
            if scenario in {"unsafe", "disabled", "approval"}:
                assert "saved this inspection" not in paused
                assert not records
                if scenario == "unsafe":
                    assert "paused the form inspection without saving progress" in paused
                    assert "browser window" not in paused and "CANARY-" not in paused
                    assert browser.events == [("open", start), ("close",)]
                elif scenario == "approval":
                    assert gate.has_pending(opts["chat_id"])
                return paused
            assert "saved this inspection" in paused, paused
            record, = records
            saved = record.read_text()
            assert record.stat().st_mode & 0o077 == 0
            assert "CANARY-" not in saved
            checkpoint = json.loads(saved)
            assert checkpoint["url"] == start and checkpoint["confirmation"] == "none"
            assert checkpoint["goal"] == "inspect the form"
            assert checkpoint["steps"] == ["Opened the public page"]
            assert checkpoint["page_marker"] and 0 <= time() - checkpoint["saved_at"] < 60

            if scenario == "expired":
                checkpoint["saved_at"] -= 86400
                saved = json.dumps(checkpoint)
                record.write_text(saved)
            if scenario == "changed":
                pages = {start: "<h1>Changed form</h1><form><input id='different'></form>"}
            resumed_browser = TakeoverBrowserFixture(pages, "", post_blocks=int(scenario == "unavailable"))
            set_browser_backend_for_tests(resumed_browser)
            if scenario == "missing_scope":
                stack.enter_context(patch("hearth_nb.browser.takeover.browser_host_scope", return_value=None))

            async def after_restart():
                if scenario == "match":
                    for overrides in ({"user_id": "different-owner"}, {"chat_id": "different-chat"},
                                      {"model_user_text": "voice transcript"}):
                        assert "inspection is complete" not in await chat("continue", **overrides)
                        assert record.read_text() == saved
                        assert not resumed_browser.events
                fallback.reset_mock()
                command = {"forget": "forget that task", "match": "continue"}.get(
                    scenario, "carry on with the form",
                )
                return await chat(command)

            # A fresh event loop cannot see the in-memory handoff keyed to the old loop.
            fallback = AsyncMock(return_value=responses[-1])
            with (
                patch.object(app.HearthOllamaProvider, "chat", fallback),
                patch.object(app.HearthOllamaProvider, "chat_stream", fallback),
            ):
                reply = await asyncio.to_thread(lambda: asyncio.run(after_restart()))
            fallback.assert_not_awaited()
            from hearth_nb.channels.telegram_approvals import approval_gate_for

            assert not approval_gate_for(settings).has_pending(opts["chat_id"])
            if scenario in {"expired", "forget", "missing_scope"}:
                assert not resumed_browser.events
            else:
                assert resumed_browser.events == [("open", start), ("close",)]
            if scenario in {"changed", "unavailable", "missing_scope"}:
                assert ("changed" if scenario == "changed" else "couldn't verify") in reply
                assert "Would you like" in reply and "inspection is complete" not in reply
                assert record.read_text() == saved
            else:
                if scenario in {"expired", "forget"}:
                    assert ("start again" if scenario == "expired" else "forgot") in reply
                assert not record.exists()
            return reply
        finally:
            reset_browser_backend_for_tests()


async def _run_takeover_fixture(data_dir: Path, prompt: str, fixture: dict) -> str:
    start, after = fixture["start_url"], fixture["resume_url"]
    next_step = fixture["next_step"]
    idle_timeout = fixture.get("idle_timeout")
    failure = None
    redirects = fixture.get("redirects", {})
    if idle_timeout:
        window, browser = _synthetic_browser(fixture["pages"], data_dir)
    elif fixture.get("fail_fetch_enable"):
        failure = _PartialFormSetup(start)
        browser = failure.browser
    else:
        browser = TakeoverBrowserFixture(fixture["pages"], "" if fixture.get("in_place_sign_in") else after)
        browser.redirects = redirects
    settings = app.HearthSettings("http://127.0.0.1:1/v1", "fixture", 4096, "", "5m", False, None, data_dir)
    route = build_turn_route(prompt, TurnIntent.WEB_RESEARCH)
    if "tool_allowlist" in fixture:
        route = replace(route, tool_allowlist=frozenset(fixture["tool_allowlist"]))
    opts = dict(settings=settings, chat_id="hea424", user_id="fixture-owner", turn_route=route,
                trace_channel="hearth-nb")
    replies = []
    password, code = uuid4().hex, uuid4().hex
    responses = [LLMResponse(None, [ToolCallRequest("open", "browser_open", {"url": start})],
                             finish_reason="tool_calls")]
    if fixture.get("unclear_step"):
        responses.append(LLMResponse(None, [ToolCallRequest("pause", "browser_request_takeover", {})],
                                     finish_reason="tool_calls"))
    model_calls_before_pause = len(responses)
    output = "The dashboard shows " + next_step + "."
    if not idle_timeout and redirects:
        output += " " + " ".join(fixture["reported_paths"])
    responses.append(LLMResponse(output))
    if idle_timeout:
        responses.append(responses[0])  # A new request after expiry can start a fresh handoff.
    provider = AsyncMock(side_effect=responses)
    with (
        patch("hearth_nb.browser.backend._TEST_BACKEND", browser),
        patch.object(app.HearthOllamaProvider, "chat", provider),
        patch.object(app.HearthOllamaProvider, "chat_stream", provider),
        patch("nanobot.utils.token_encoding.warmup_token_encoding"),
        patch("hearth_nb.integrity_hook.classify_tool_result", wraps=classify_tool_result) as classify,
    ):
        try:
            if idle_timeout:
                async def chat(message):
                    return await app.chat(message, **opts)
                return await _exercise_idle_takeover(window, browser, chat, prompt, fixture, data_dir)
            replies.append(await app.chat(prompt, **opts))
            if failure:
                failure.assert_stopped()
                assert failure.error not in replies[0]
                assert await handle_takeover_reply(
                    settings, None, opts["trace_channel"], opts["chat_id"], opts["user_id"], "done, continue", typed=True,
                ) is None
                forwarded = failure.post.fetch.await_count + failure.post.continue_.await_count
                return f"{replies[0]}\nForm POSTs forwarded: {forwarded}"
            if not fixture.get("enabled", True):
                assert browser.events == [("open", start), ("close",)]
                assert provider.await_count == 1
                return replies[0]
            assert 'Reply "done, continue"' in replies[0]
            expected = [("open", start), ("foreground", start)]
            assert browser.events == expected
            assert provider.await_count == model_calls_before_pause
            # These values are typed in the synthetic tab. No Hearth action reads them.
            browser.manual_inputs = (password, code)
            for message in fixture["while_paused"]:
                replies.append(await app.chat(message, **opts))
                assert 'Reply "done, continue"' in replies[-1]
                assert provider.await_count == model_calls_before_pause
                assert browser.events == expected
            replies.append(await app.chat("continue", **(opts | {"user_id": "wrong-sender"})))
            assert browser.events == expected
            if fixture.get("in_place_sign_in"):
                replies.append(await app.chat("done, continue", **opts))
                assert "open a task page on the same site" in replies[-1]
                assert provider.await_count == model_calls_before_pause and browser.events == expected
                browser.resume_url = after  # The user selected a landing page in the browser.
            replies.append(await app.chat(fixture["command"], **opts))
            if fixture["command"] == "stop":
                assert browser.events == expected + [("close",)]
                assert provider.await_count == model_calls_before_pause
            else:
                assert browser.events == expected + [("hand back", after), ("open", after), ("close",)]
                assert provider.await_count == model_calls_before_pause + 1
                # The local provider sees the freshly read page and the original goal.
                messages = provider.await_args.kwargs["messages"]
                tool_names = {tool["function"]["name"] for tool in provider.await_args.kwargs["tools"]}
                assert "browser_open" in tool_names and tool_names <= route.tool_allowlist
                tool_message, = [message for message in messages if message["role"] == "tool"]
                assert any(prompt in message["content"] for message in messages if message["role"] == "user")
                assert next_step in tool_message["content"] and "HEARTH_UNTRUSTED_PAGE_START" in tool_message["content"]
                recovery_tool = "browser_read" if "browser_read" in route.tool_allowlist else "browser_open"
                assert any(call.args[0] == recovery_tool and next_step in call.args[1]
                           for call in classify.call_args_list)
                if fixture.get("in_place_sign_in"):
                    assert len(tool_message["content"]) <= 2400
                    # HEA-421: a long page is cut to its matching parts and says so, not to a saved-file preview.
                    assert "[tool output persisted]" not in tool_message["content"]
                    assert "This page is long." in tool_message["content"], tool_message["content"]
            runtime = tracing.get_tracing(settings)
            assert runtime is not None
            turns = runtime.store.recent_turns()
            spans = [runtime.store.spans_for(turn["trace_id"]) for turn in turns]
            if browser.redirects:
                # Format through the installed logging filter, using a local handler to avoid global setup.
                stream = StringIO()
                handler = logging.StreamHandler(stream)
                handler.addFilter(_SecretLogFilter(()))
                handler.handle(logging.LogRecord(__name__, logging.INFO, __file__, 0, "%s", (output,), None))
                for surface in (stream.getvalue(), repr((turns, spans)), "\n".join(replies)):
                    assert fixture["readable_path"] in surface
                    for token_form in fixture["token_forms"]:
                        assert token_form not in surface
            observed = repr((replies, provider.await_args_list, turns, spans))
            assert password not in observed and code not in observed
            if query := urlsplit(after).query:
                assert query not in observed
                assert all(value not in observed for _, value in parse_qsl(query) if value)
            return replies[-1]
        finally:
            if idle_timeout:
                window.on_close = None
                if not browser.manual_control and not window.closed:
                    await browser.close()
            if browser.manual_control:
                await app.chat("stop", **opts)


class SyntheticTakeoverWindow:
    """Playwright edge for the idle journey. No browser, network, or profile data leaves the fixture."""

    def __init__(self, pages):
        self.pages = pages
        self.closed = False
        self.closed_event = asyncio.Event()
        self.fetched = []
        self.page = SimpleNamespace(
            url="about:blank", is_closed=lambda: self.closed, goto=self.goto,
            bring_to_front=AsyncMock(), on=Mock(),
        )
        self.page.main_frame = SimpleNamespace(page=self.page, parent_frame=None)
        self.listeners = {}
        self.bindings = {}
        self.cdp = SimpleNamespace(
            on=lambda event, callback: self.listeners.setdefault(event, []).append(callback),
            remove_listener=lambda event, callback: self.listeners[event].remove(callback),
            send=self.send,
        )
        self.route_web_socket = AsyncMock()
        self.new_page = AsyncMock(return_value=self.page)
        self.new_cdp_session = AsyncMock(return_value=self.cdp)
        self.on_close = None

    async def route(self, pattern, handler):
        self.route_request = handler

    async def send(self, method, params=None):
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "top"}}}
        if method == "Runtime.addBinding":
            self.bindings[params["name"]] = params["executionContextName"]
        if method == "Page.addScriptToEvaluateOnNewDocument":
            return {"identifier": params["worldName"]}
        if method == "Fetch.continueRequest":
            self.marked = params.get("url")
        return {"windowId": 1}

    async def dispatch(self, url, method="GET", body=None):
        request = SimpleNamespace(
            url=url, method=method, frame=self.page.main_frame, resource_type="document",
            is_navigation_request=lambda: True, redirected_from=None, post_data_buffer=body,
        )
        status = None

        async def fulfill(*, response=None, **kwargs):
            nonlocal status
            status = response.status if response else kwargs["status"]

        async def fetch(**kwargs):
            self.fetched.append((method, kwargs.get("url", url)))
            return SimpleNamespace(status=200, headers={}, dispose=AsyncMock())

        await self.route_request(
            SimpleNamespace(abort=AsyncMock(), continue_=AsyncMock(), fetch=fetch, fulfill=fulfill), request,
        )
        return status, request

    async def goto(self, url, **kwargs):
        self.page.url = url
        if url == "about:blank":
            return None
        if kwargs["wait_until"] == "domcontentloaded":
            # The synthetic site challenges the automated navigation with a sign-in response.
            return SimpleNamespace(status=401)
        status, request = await self.dispatch(url)
        assert status == 200 and url in self.pages
        return SimpleNamespace(status=status, request=request)

    async def close(self):
        if self.on_close:
            await self.on_close()
        self.closed = True
        self.closed_event.set()

    async def emit(self, event, **payload):
        for listener in tuple(self.listeners.get(event, ())):
            if inspect.isawaitable(result := listener(payload)):
                await result

    async def authorize_post(self, url):
        # Model the Chromium events for a native submit paused at the routing boundary.
        name = next(name for name in self.bindings if name == self.bindings[name]
                    and len(name) == 32)
        await self.emit("Runtime.executionContextCreated", context={
            "name": name, "id": 1, "auxData": {"frameId": "top"},
        })
        await self.emit("Runtime.bindingCalled", name=name, executionContextId=1, payload=f'"{url}"')
        await self.emit("Page.frameRequestedNavigation", frameId="top", url=url,
                        reason="formSubmissionPost", disposition="currentTab")
        await self.emit("Network.requestWillBeSent", frameId="top", type="Document", hasUserGesture=True,
                        requestId="request", loaderId="request", request={"method": "POST", "url": url})
        await self.emit("Fetch.requestPaused", frameId="top", resourceType="Document",
                        requestId="paused", networkId="request", request={
                            "method": "POST", "url": url,
                            "headers": {"content-type": "application/x-www-form-urlencoded"},
                            "postDataEntries": [{"bytes": "YT1i"}],
                        })
        assert self.marked and self.marked != url
        return self.marked


def _lock_fixture_profile(stack, data_dir):
    with patch.dict(environ, HEARTH_DATA_DIR=str(data_dir)):
        get_settings.cache_clear()
        try:
            return stack.enter_context(lock_signed_in_profile())
        finally:
            get_settings.cache_clear()


def _synthetic_browser(pages, data_dir):
    window = SyntheticTakeoverWindow(pages)
    browser = PlaywrightBrowserBackend(signed_in=True, takeover=nb_browser_takeover_enabled())
    _lock_fixture_profile(browser._profile_lock, data_dir)
    browser._context = window
    return window, browser


async def _exercise_idle_takeover(window, browser, chat, prompt, fixture, data_dir):
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0

    async def advance(seconds):
        nonlocal elapsed
        elapsed += seconds
        # Cross an event-loop timer boundary after advancing the monotonic clock.
        tick = loop.create_future()
        timer = loop.call_later(0, tick.set_result, None)
        try:
            await tick
        finally:
            timer.cancel()

    with patch.object(loop, "time", lambda: clock() + elapsed):
        reply = await chat(prompt)
        if not fixture.get("enabled", True):
            assert 'Reply "done, continue"' not in reply and window.closed
            window.page.bring_to_front.assert_not_awaited()
            return reply

        assert 'Reply "done, continue"' in reply
        assert not window.closed
        try:
            with ExitStack() as stack:
                _lock_fixture_profile(stack, data_dir)
                raise AssertionError("The manual window must hold the profile lock")
        except BlockingIOError:
            pass
        await advance(240)
        for binding in window.bindings:
            if binding.startswith("hearth_activity_"):
                await window.emit("Runtime.bindingCalled", name=binding, payload="", executionContextId=2)
        await advance(61)
        assert not window.closed, "Trusted activity must keep the manual window open"

        await advance(238)
        assert not window.closed
        target = fixture["start_url"] + "/submit"
        approved = await window.authorize_post(target)
        status, _ = await window.dispatch(approved, "POST", b"a=b")
        assert status == 200 and ("POST", target) in window.fetched
        marked = await window.authorize_post(target)
        approval = browser._manual_form_post
        posts_before_expiry = [request for request in window.fetched if request[0] == "POST"]

        async def try_post_during_close():
            # Neither a new POST nor an already marked POST may reach the site.
            await window.dispatch(target, "POST", b"a=b")
            await window.dispatch(marked, "POST", b"a=b")
            assert [request for request in window.fetched if request[0] == "POST"] == posts_before_expiry
            assert approval.consume(marked, len(b"a=b")) is None

        window.on_close = try_post_during_close
        await advance(2)
        try:
            await asyncio.wait_for(window.closed_event.wait(), 2)
        except TimeoutError:
            raise AssertionError("The abandoned manual window did not close after five minutes") from None
        late_reply = await chat("done, continue")
        assert 'Reply "done, continue"' not in late_reply
        assert fixture["next_step"] in late_reply

        # Opening the next window reacquires the real profile lock.
        fresh, fresh_browser = _synthetic_browser(fixture["pages"], data_dir)
        with patch("hearth_nb.browser.backend._TEST_BACKEND", fresh_browser):
            try:
                assert 'Reply "done, continue"' in await chat(prompt)
                assert "I stopped the browser task." in await chat("stop")
                await advance(301)
                assert fresh.closed
            finally:
                if not fresh.closed:
                    await fresh_browser.close()
        return late_reply
