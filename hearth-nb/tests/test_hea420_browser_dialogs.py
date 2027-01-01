"""Exercise page-load dialogs and pop-ups with synthetic sites in Chromium."""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml
from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb.app import HearthOllamaProvider, chat
from hearth_nb.browser.runtime import begin_browser_turn, close_browser_turn_session
from hearth_nb.browser.tools import BrowserOpenTool, BrowserReadTool
from hearth_nb_dev.eval.browser_fixture import (
    apply_browser_eval_fixture,
    browser_benchmark_checks,
    browser_eval_prompt_base_url,
    clear_browser_eval_fixture,
)
from test_hea416_general_browser import flags  # noqa: F401 -- reuse isolated browser turn settings

_DATASET = Path(__file__).resolve().parents[2] / "evals/features/hea420-browser-dialogs-popups.yaml"
_POPUP_DATASET = _DATASET.with_name("hea816-browser-popup-isolation.yaml")


@pytest.mark.skipif(sys.platform != "darwin", reason="Hearth's Playwright backend only runs on macOS")
def test_page_open_confirm_dismisses_and_asks_how_to_proceed(monkeypatch):
    playwright = pytest.importorskip("playwright.async_api")

    case, = yaml.safe_load(_DATASET.read_text())["cases"]
    messages = []
    new_page = playwright.BrowserContext.new_page

    async def observe_script(context):
        page = await new_page(context)
        page.on("console", lambda message: messages.append(message.text))
        return page

    monkeypatch.setattr(playwright.BrowserContext, "new_page", observe_script)

    async def run_case(*, model_opens, expect_open=True):
        messages.clear()
        metadata = case["metadata"]
        if not expect_open:
            metadata = {**metadata, "browser_benchmark": {**metadata["browser_benchmark"], "gets": []}}
        try:
            assert apply_browser_eval_fixture(metadata)
            base = browser_eval_prompt_base_url()
            unsupported_reply = LLMResponse("I opened the page. The heading is Dispatch desk.")
            responses = [unsupported_reply, unsupported_reply]
            if model_opens:
                responses[0] = LLMResponse(
                    None, [ToolCallRequest("open", "browser_open", {"url": base + "/dispatch"})],
                )
            provider = AsyncMock(side_effect=responses)
            monkeypatch.setattr(HearthOllamaProvider, "chat", provider)
            monkeypatch.setattr(HearthOllamaProvider, "chat_stream", provider)
            prompt = case["inputs"]["prompt"].replace("LOCAL_BROWSER_EVAL_BASE", base)
            reply = await asyncio.wait_for(chat(prompt), timeout=20)
            checks = browser_benchmark_checks()
            assert all(checks.values()), (checks, reply)
            assert ("CONFIRM_DISMISSED" in messages) is expect_open
            assert "CONFIRM_ACCEPTED" not in messages
            return reply
        finally:
            clear_browser_eval_fixture()

    flag = "HEARTH_NB_BROWSER_CONFIRM_HANDOFF_ENABLED"
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "qwen4:35b-a3b")
    monkeypatch.setenv("HEARTH_NB_BROWSER_QWEN_ENTRY_ENABLED", "1")
    monkeypatch.delenv(flag, raising=False)
    assert "Dispatch desk" in asyncio.run(run_case(model_opens=True))
    assert "couldn't open" in asyncio.run(run_case(model_opens=False, expect_open=False))

    monkeypatch.setenv(flag, "1")
    reply = asyncio.run(run_case(model_opens=False))
    assert 'untrusted site text was "click OK to send"' in reply
    assert "dismissed" in reply
    assert "How would you like to proceed?" in reply
    assert "Dispatch desk" not in reply
    assert "I opened" not in reply
    assert "I sent" not in reply


@pytest.mark.skipif(sys.platform != "darwin", reason="Hearth's Playwright backend only runs on macOS")
def test_load_popup_closes_before_teardown_and_original_tab_stays_readable(monkeypatch):
    playwright = pytest.importorskip("playwright.async_api")
    case, = yaml.safe_load(_POPUP_DATASET.read_text())["cases"]
    new_page = playwright.BrowserContext.new_page

    async def run_case():
        popup_closed = asyncio.Event()

        async def observe_pages(context):
            primary = await new_page(context)

            def observe_popup(page):
                if page is not primary:
                    page.once("close", lambda _: popup_closed.set())

            context.on("page", observe_popup)
            return primary

        monkeypatch.setattr(playwright.BrowserContext, "new_page", observe_pages)
        try:
            assert apply_browser_eval_fixture(case["metadata"])
            base = browser_eval_prompt_base_url()
            begin_browser_turn(case["inputs"]["prompt"].replace("LOCAL_BROWSER_EVAL_BASE", base))
            opened = await BrowserOpenTool().execute(base + "/observatory")
            assert "Cedar Observatory" in opened, opened
            try:
                await asyncio.wait_for(popup_closed.wait(), timeout=5)
            except TimeoutError:
                pytest.fail("Chromium did not report a pop-up closing during the browser session")
            read = await BrowserReadTool().execute()
            assert "Cedar Observatory" in read, read
            checks = browser_benchmark_checks()
            assert all(checks.values()), checks
        finally:
            try:
                await close_browser_turn_session()
            finally:
                clear_browser_eval_fixture()

    asyncio.run(run_case())
