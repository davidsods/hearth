"""Exercise the confirm handoff through chat with the synthetic site in Chromium."""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml
from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb.app import HearthOllamaProvider, chat
from hearth_nb_dev.eval.browser_fixture import (
    apply_browser_eval_fixture,
    browser_benchmark_checks,
    browser_eval_prompt_base_url,
    clear_browser_eval_fixture,
)
from test_hea416_general_browser import flags  # noqa: F401 -- reuse isolated browser turn settings

_DATASET = Path(__file__).resolve().parents[2] / "evals/features/hea420-browser-dialogs-popups.yaml"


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

    # Simulate a model that would claim success even after the tool reports a stop.
    async def run_case():
        try:
            assert apply_browser_eval_fixture(case["metadata"])
            base = browser_eval_prompt_base_url()
            responses = [
                LLMResponse(None, [ToolCallRequest("open", "browser_open", {"url": base + "/dispatch"})]),
                LLMResponse("I opened the page. The heading is Dispatch desk."),
            ]
            provider = AsyncMock(side_effect=responses)
            monkeypatch.setattr(HearthOllamaProvider, "chat", provider)
            monkeypatch.setattr(HearthOllamaProvider, "chat_stream", provider)
            prompt = case["inputs"]["prompt"].replace("LOCAL_BROWSER_EVAL_BASE", base)
            reply = await asyncio.wait_for(chat(prompt), timeout=20)
            assert all(browser_benchmark_checks().values()), browser_benchmark_checks()
            assert "CONFIRM_DISMISSED" in messages
            assert "CONFIRM_ACCEPTED" not in messages
            return reply
        finally:
            clear_browser_eval_fixture()

    flag = "HEARTH_NB_BROWSER_CONFIRM_HANDOFF_ENABLED"
    monkeypatch.delenv(flag, raising=False)
    assert "Dispatch desk" in asyncio.run(run_case())

    messages.clear()
    monkeypatch.setenv(flag, "1")
    reply = asyncio.run(run_case())
    assert 'untrusted site text was "click OK to send"' in reply
    assert "dismissed" in reply
    assert "How would you like to proceed?" in reply
    assert "Dispatch desk" not in reply
