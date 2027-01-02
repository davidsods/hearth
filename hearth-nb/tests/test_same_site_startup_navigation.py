"""HEA-623 browser-tool regressions using real Chromium and synthetic HTTP."""

import asyncio

import pytest
from test_hea607_page_scripts import chromium as chromium

from hearth_nb.browser.runtime import begin_browser_turn, close_browser_turn_session
from hearth_nb.browser.tools import BrowserOpenTool, BrowserReadTool
from hearth_nb_dev.eval.browser_fixture import (
    apply_browser_eval_fixture,
    browser_benchmark_checks,
    browser_eval_prompt_base_url,
    clear_browser_eval_fixture,
)


@pytest.mark.parametrize("case", ["same-site", "cross-site", "shared-limit"])
def test_startup_script_navigation_uses_http_redirect_policy(chromium, monkeypatch, case):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_SCRIPT_REDIRECT_ENABLED", "1")
    monkeypatch.delenv("HEARTH_NB_EGRESS_PROXY_PORT", raising=False)

    pages = {
        "/start": "<script>location.href='/next'</script>",
        "/answer": """<h1>Weekend hours: 11 AM to 3 PM</h1>
            <script>addEventListener('load', () => { location.href = '/late'; });</script>""",
    }
    responses = {"/next": {"status": 302, "location": "/answer"}}
    gets = ["/start", "/next", "/answer"]
    if case == "cross-site":
        pages["/start"] = "<script>location.href='https://other.example/hours?token=synthetic-secret'</script>"
        gets = ["/start"]
    elif case == "shared-limit":
        responses = {
            "/" + str(i): {"status": 302, "location": "/" + str(i + 1) if i < 3 else "/next"}
            for i in range(4)
        }
        pages["/start"] = "<script>location.href='/0'</script>"
        responses["/next"] = {"status": 302, "location": "/answer"}
        gets = ["/start", "/0", "/1", "/2", "/3", "/next"]

    async def run():
        try:
            apply_browser_eval_fixture({
                "browser_eval_pages": pages,
                "browser_eval_responses": responses,
                "browser_benchmark": {
                    "synthetic_origin": "https://fernway-hours.example",
                    "gets": gets,
                    "gets_once": gets,
                },
            })
            url = browser_eval_prompt_base_url() + "/start"
            begin_browser_turn(f"Use your browser to open {url} and tell me the weekend hours.")
            reply = await BrowserOpenTool().execute(url=url)
            if case == "same-site":
                assert "Weekend hours: 11 AM to 3 PM" in str(reply)
                assert "Weekend hours: 11 AM to 3 PM" in str(await BrowserReadTool().execute())
            elif case == "cross-site":
                assert reply.is_error
                assert "different site" in str(reply)
                assert "https://other.example/hours" in str(reply)
                assert "synthetic-secret" not in str(reply)
            else:
                assert reply.is_error
                assert "Weekend hours" not in str(reply)
            checks = browser_benchmark_checks()
            assert all(checks.values()), checks
        finally:
            await close_browser_turn_session()
            clear_browser_eval_fixture()

    asyncio.run(run())
