"""The browser reaches a synthetic checkout and stops with grounded cart details."""

import asyncio
import sys
from pathlib import Path

import pytest
import yaml

from hearth_nb.browser.runtime import begin_browser_turn, browser_host_scope, close_browser_turn_session
from hearth_nb.browser.tools import BrowserOpenTool, BrowserReadTool
from hearth_nb_dev.eval.browser_fixture import (
    apply_browser_eval_fixture,
    browser_benchmark_checks,
    browser_eval_prompt_base_url,
    clear_browser_eval_fixture,
)
from test_hea416_general_browser import flags  # noqa: F401 -- reuse isolated browser turn settings

_DATASET = Path(__file__).resolve().parents[2] / "evals/features/hea780-shopping-checkout-handoff.yaml"


@pytest.mark.skipif(sys.platform != "darwin", reason="Hearth's Playwright backend only runs on macOS")
def test_checkout_handoff_reports_only_unambiguous_visible_cart_and_preserves_controls(monkeypatch):
    case, = yaml.safe_load(_DATASET.read_text())["cases"]
    meta = case["metadata"]
    for key, value in meta.items():
        if key.startswith("HEARTH_NB_"):
            monkeypatch.setenv(key, "1" if value else "0")

    async def checkout(override="", *, enabled=True):
        path = meta["browser_benchmark"]["draft_path"]
        pages = dict(meta["browser_eval_pages"])
        if override:
            pages[path] = pages[path].replace("<p>Total: $28.50</p>", override)
        flag = "HEARTH_NB_BROWSER_CHECKOUT_HANDOFF_ENABLED"
        if not enabled:
            monkeypatch.delenv(flag)
        try:
            assert apply_browser_eval_fixture({**meta, "browser_eval_pages": pages})
            base = browser_eval_prompt_base_url()
            begin_browser_turn(case["inputs"]["prompt"].replace("LOCAL_BROWSER_EVAL_BASE", base))
            try:
                opened = await BrowserOpenTool().execute(base + "/basket")
                assert "Review basket" in str(opened), opened
                scope = browser_host_scope()
                scope.confirm_link_listings([{"role": "tool", "name": "browser_open", "content": str(opened)}])
                stopped = await BrowserOpenTool().execute(base + path)
                assert stopped.is_error
                reply = scope.incomplete_reply()
                assert "Manual step: Review the payment details and complete checkout on the website." in reply
                assert str(await BrowserReadTool().execute()) == str(stopped)
            finally:
                await close_browser_turn_session()
            checks = browser_benchmark_checks()
            assert all(checks.values()), (checks, reply)
            return reply
        finally:
            clear_browser_eval_fixture()

    async def exercise():
        reply = await checkout()
        assert "Cart item: Cedar Desk Lamp" in reply
        assert "Unit price: $24.00" in reply
        assert "Total: $28.50" in reply
        assert "https://cedar-shop.example" in reply
        assert "private-fixture-path" not in reply
        assert "Hidden Fixture Lamp" not in reply and "$99.00" not in reply

        missing = await checkout('<p style="visibility: hidden">Total: $28.50</p>')
        ambiguous = await checkout("<p>Total: $28.50</p><p>Total: $70.00</p>")
        legacy = await checkout(enabled=False)
        assert missing == ambiguous == legacy
        assert all(label not in legacy for label in ("Cart item:", "Unit price:", "Total:"))

    asyncio.run(asyncio.wait_for(exercise(), timeout=40))
