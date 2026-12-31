"""HEA-757: refresh the visible price after a same-document address change."""

import asyncio
from pathlib import Path

import test_hea607_page_scripts as browser_script_tests
import yaml
from hearth_nb.browser.runtime import begin_browser_turn, close_browser_turn_session
from hearth_nb.browser.tools import BrowserOpenTool
from hearth_nb_dev.eval.browser_fixture import (
    apply_browser_eval_fixture,
    browser_benchmark_checks,
    browser_eval_prompt_base_url,
    clear_browser_eval_fixture,
)

chromium = browser_script_tests.chromium


def test_hea757_open_returns_delayed_price_at_updated_url_without_reloading(chromium, monkeypatch):
    dataset = Path(__file__).resolve().parents[2] / "evals/features/hea757-price-after-url-update.yaml"
    fixture = yaml.safe_load(dataset.read_text(encoding="utf-8"))["cases"][0]["metadata"]
    for key, value in fixture.items():
        if key.startswith("HEARTH_NB_"):
            monkeypatch.setenv(key, "1" if value else "0")
    monkeypatch.delenv("HEARTH_NB_EGRESS_PROXY_PORT", raising=False)

    async def run():
        try:
            apply_browser_eval_fixture(fixture)
            url = browser_eval_prompt_base_url() + "/listing"
            begin_browser_turn(f"Open {url} and tell me the price")
            result = str(await BrowserOpenTool().execute(url=url))
            assert f"Opened {url}/brass" in result
            assert "Price: USD 61.25 | Redirect blocked" in result
            assert "48.30" not in result
            checks = browser_benchmark_checks()
            assert all(checks.values()), checks
        finally:
            await close_browser_turn_session()
            clear_browser_eval_fixture()

    asyncio.run(run())
