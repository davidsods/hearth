"""Exercise the chat handoff with a synthetic browser and a scripted local provider."""

import logging
from dataclasses import replace
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb import app, tracing
from hearth_nb.browser.backend import FakeBrowserBackend
from hearth_nb.browser.route_policy import dispatch_takeover_route
from hearth_nb.browser.scope import navigation_url
from hearth_nb.channels.telegram import _SecretLogFilter
from hearth_nb.integrity_hook import classify_tool_result
from hearth_nb.intent_router import TurnIntent, build_turn_route


class TakeoverBrowserFixture(FakeBrowserBackend):
    def __init__(self, pages: dict[str, str], resume_url: str) -> None:
        super().__init__(fixtures=pages)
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


async def run_browser_takeover_fixture(data_dir: Path, prompt: str, fixture: dict) -> str:
    start, after = fixture["start_url"], fixture["resume_url"]
    next_step = fixture["next_step"]
    browser = TakeoverBrowserFixture(fixture["pages"], "" if fixture.get("in_place_sign_in") else after)
    browser.redirects = fixture.get("redirects", {})
    settings = app.HearthSettings("http://127.0.0.1:1/v1", "fixture", 4096, "", "5m", False, None, data_dir)
    route = build_turn_route(prompt, TurnIntent.WEB_RESEARCH)
    if "tool_allowlist" in fixture:
        route = replace(route, tool_allowlist=frozenset(fixture["tool_allowlist"]))
    opts = dict(settings=settings, chat_id="hea424", user_id="fixture-owner", turn_route=route)
    replies = []
    password, code = uuid4().hex, uuid4().hex
    responses = [LLMResponse(None, [ToolCallRequest("open", "browser_open", {"url": start})],
                             finish_reason="tool_calls")]
    if fixture.get("unclear_step"):
        responses.append(LLMResponse(None, [ToolCallRequest("pause", "browser_request_takeover", {})],
                                     finish_reason="tool_calls"))
    model_calls_before_pause = len(responses)
    output = "The dashboard shows " + next_step + "."
    if browser.redirects:
        output += " " + " ".join(fixture["reported_paths"])
    responses.append(LLMResponse(output))
    provider = AsyncMock(side_effect=responses)
    with (
        patch("hearth_nb.browser.backend._TEST_BACKEND", browser),
        patch.object(app.HearthOllamaProvider, "chat", provider),
        patch.object(app.HearthOllamaProvider, "chat_stream", provider),
        patch("nanobot.utils.token_encoding.warmup_token_encoding"),
        patch("hearth_nb.integrity_hook.classify_tool_result", wraps=classify_tool_result) as classify,
    ):
        try:
            replies.append(await app.chat(prompt, **opts))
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
            if browser.manual_control:
                await app.chat("stop", **opts)
