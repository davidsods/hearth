"""Exercise a prompt raised while the main tab is still settling in Chromium."""

import asyncio
import sys
from pathlib import Path

import pytest
import yaml

from hearth_nb.browser.runtime import begin_browser_turn, close_browser_turn_session
from hearth_nb.browser.tools import BrowserOpenTool, BrowserReadTool
from hearth_nb_dev.eval.browser_fixture import (
    apply_browser_eval_fixture,
    browser_benchmark_checks,
    browser_eval_prompt_base_url,
    clear_browser_eval_fixture,
)
from test_hea416_general_browser import flags  # noqa: F401 -- reuse isolated browser turn settings

_DATASET = Path(__file__).resolve().parents[2] / "evals/features/hea834-post-load-prompt.yaml"


@pytest.mark.skipif(sys.platform != "darwin", reason="Hearth's Playwright backend only runs on macOS")
@pytest.mark.parametrize("handoff_enabled", [True, False], ids=["opted-in", "default-off"])
def test_post_load_prompt_dismisses_with_null_and_stops_browser_turn(monkeypatch, handoff_enabled):
    playwright = pytest.importorskip("playwright.async_api")
    case, = yaml.safe_load(_DATASET.read_text())["cases"]
    new_page = playwright.BrowserContext.new_page
    flag = "HEARTH_NB_BROWSER_CONFIRM_HANDOFF_ENABLED"
    if handoff_enabled:
        monkeypatch.setenv(flag, "1")
    else:
        monkeypatch.delenv(flag, raising=False)

    async def run_case():
        messages = []
        result_reported = asyncio.Event()

        def observe_console(message):
            messages.append(message.text)
            if message.text.startswith("PROMPT_RESULT:"):
                result_reported.set()

        async def observe_page(context):
            page = await new_page(context)
            page.on("console", observe_console)
            return page

        monkeypatch.setattr(playwright.BrowserContext, "new_page", observe_page)
        try:
            assert apply_browser_eval_fixture(case["metadata"])
            base = browser_eval_prompt_base_url()
            begin_browser_turn(case["inputs"]["prompt"].replace("LOCAL_BROWSER_EVAL_BASE", base))
            reply = await BrowserOpenTool().execute(base + "/intake")
            await asyncio.wait_for(result_reported.wait(), timeout=5)
            assert "PROMPT_RESULT:null" in messages
            assert "PROMPT_ACCEPTED" not in messages
            if handoff_enabled:
                assert 'untrusted site text was "Enter the intake code"' in reply
                assert "dismissed a website prompt" in reply
                assert "How would you like to proceed?" in reply
                assert "Intake desk" not in reply
                assert await BrowserReadTool().execute() == reply
            else:
                assert "Intake desk" in reply
                assert "dismissed a website prompt" not in reply
            checks = browser_benchmark_checks()
            assert all(checks.values()), checks
        finally:
            try:
                await close_browser_turn_session()
            finally:
                clear_browser_eval_fixture()

    asyncio.run(run_case())
