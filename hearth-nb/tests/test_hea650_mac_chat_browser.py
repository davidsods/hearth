"""Hermetic browser reads through the existing agent with a Mac-scoped key."""

import asyncio
import json
import socket
import subprocess
from uuid import uuid4

import pytest
from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb.app import HearthOllamaProvider, chat
from hearth_nb.browser.backend import set_browser_backend_for_tests
from hearth_nb_dev.eval.browser_fixture import apply_browser_eval_fixture, clear_browser_eval_fixture
from hearth_nb_dev.eval.browser_route_fixture import BrowserActionRouteFixture

URL = "https://browser.example/exhibit"
PROMPT = f"Use your browser to open {URL} and tell me the page heading."
CLICK_PROMPT = PROMPT + " Then click #large-text."
HEADINGS = ("Copper Kite Collection", "Paper Lantern Archive")


@pytest.fixture
def browser_chat(monkeypatch, tmp_path):
    for key, value in {
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "HEARTH_DATA_DIR": str(tmp_path / "data"),
        "HEARTH_HEARTH_DB": str(tmp_path / "hearth.db"),
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:1/v1",
        "HEARTH_INTENT_ROUTER": "deterministic",
        "HEARTH_TRACING": "0",
        "HEARTH_INSTALL_RAM_GB": "32",
        "HEARTH_NB_BROWSER_ENABLED": "1",
        "HEARTH_NB_BROWSER_ACTIONS_ENABLED": "0",
        "HEARTH_NB_BROWSER_SITE_LINKS_ENABLED": "0",
        "HEARTH_NB_URL_PREFETCH_ENABLED": "0",
    }.items():
        monkeypatch.setenv(key, value)

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected live network, fallback fetch or subprocess")

    def resolve_fixture(host, *args, **kwargs):
        if host != "browser.example":
            forbidden()
        raise socket.gaierror(socket.EAI_NONAME, "Synthetic browser fixture")

    # Keep nanobot from downloading its optional token-counting data.
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", resolve_fixture)
    monkeypatch.setattr(subprocess, "Popen", forbidden)

    def ask(heading, *, prompt=PROMPT, unavailable=False):
        audit = tmp_path / f"egress-{uuid4()}.jsonl"
        monkeypatch.setenv("HEARTH_EGRESS_LOG", str(audit))
        html = f'<h1>{heading}</h1><input type="checkbox" id="large-text" aria-label="Large text">'
        browser = BrowserActionRouteFixture({URL: html}, {"large-text": False})
        if unavailable:
            apply_browser_eval_fixture({"browser_eval_no_chromium_pages": {URL: html}})
        else:
            set_browser_backend_for_tests(browser)
        offered = set()

        async def respond(self, messages, *args, **kwargs):
            offered.update(tool["function"]["name"] for tool in kwargs.get("tools") or ())
            results = {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}
            if "open" not in results:
                return LLMResponse(None, [ToolCallRequest("open", "browser_open", {"url": URL})])
            if "isn't installed" in results["open"]:
                # A model can invent success even after a failed open.
                return LLMResponse("The heading is Imaginary Gallery.")
            if "read" not in results:
                return LLMResponse(None, [ToolCallRequest("read", "browser_read", {})])
            if prompt == CLICK_PROMPT and "click" not in results:
                return LLMResponse(None, [ToolCallRequest("click", "browser_click", {"target": "#large-text"})])
            lines = iter(results["read"].splitlines())
            for line in lines:
                if line.startswith("HEARTH_UNTRUSTED_PAGE_START:"):
                    return LLMResponse(next(lines))
            pytest.fail("The browser read did not return page text")

        monkeypatch.setattr(HearthOllamaProvider, "chat", respond)
        monkeypatch.setattr(HearthOllamaProvider, "chat_stream", respond)
        # The trusted Mac channel is Mail-only today. Exercise the general agent with
        # the same conversation namespace while native bridge wiring is pending.
        try:
            reply = asyncio.run(chat(prompt, chat_id=f"mac:{uuid4()}", user_id="fixture-owner"))
        finally:
            clear_browser_eval_fixture()
        assert "browser_click" not in offered
        assert "web_fetch" not in offered
        assert not browser.edits and not browser.dispatched
        rows = map(json.loads, audit.read_text().splitlines()) if audit.exists() else ()
        browser_hosts = {row["host"] for row in rows if row["kind"] == "browser_request"}
        if unavailable:
            assert not browser_hosts, "Browser failure attempted a fallback fetch"
        else:
            assert browser_hosts == {"browser.example"}
            assert browser.fetched == [URL]
        return reply

    return ask


@pytest.mark.parametrize("request_click", [False, True], ids=["read", "requested-click"])
def test_mac_scoped_browser_reply_tracks_page_heading(browser_chat, request_click):
    prompt = CLICK_PROMPT if request_click else PROMPT
    for heading in HEADINGS:
        reply = browser_chat(heading, prompt=prompt)
        assert reply == heading


def test_mac_scoped_browser_unavailable_explains_without_fetching(browser_chat):
    # The fallback fixture has readable content at the requested URL. The click
    # request requires the browser, so the agent must not fall back to that reader.
    reply = browser_chat(HEADINGS[0], prompt=CLICK_PROMPT, unavailable=True)
    assert "I couldn't open" in reply
    assert "Hearth's browser isn't installed on this Mac" in reply
    assert "Imaginary Gallery" not in reply
    assert HEADINGS[0] not in reply
