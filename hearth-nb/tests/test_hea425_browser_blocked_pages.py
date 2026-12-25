"""Offline browser_open failures. Only the two existing handoffs use the action flag."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from hearth_nb.action_verify import classify_tool_result
from hearth_nb.browser.backend import PlaywrightBrowserBackend, _navigation_timeout
from hearth_nb.browser.runtime import begin_browser_turn, browser_host_scope, set_browser_session
from hearth_nb.browser.tools import BrowserOpenTool
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.web_search_runtime import is_page_fetch_failure_tool_message

URL = "https://library.example/catalog"
PROMPT = f"Summarize {URL}"
DATA = Path(__file__).resolve().parents[2] / "evals/features/hea425-browser-blocked-pages.yaml"
CASES = yaml.safe_load(DATA.read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["id"])
def test_failed_open(case, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", str(int("stop" in case)))
    backend = PlaywrightBrowserBackend()
    backend._context = object()
    backend._page = SimpleNamespace(
        url=URL, main_frame=object(), content=AsyncMock(return_value=case.get("html", "fictional catalog")),
        inner_text=AsyncMock(return_value="fictional catalog"),
    )
    monkeypatch.setattr(backend, "_ensure_primary_page", AsyncMock(return_value=None))
    monkeypatch.setattr(backend, "_blank_page", AsyncMock())

    async def goto(url, **kwargs):
        assert browser_host_scope().allow_top_level_request(url)
        if case["id"] == "timeout":
            raise TimeoutError("fictional diagnostic")
        request = Mock(url=url, redirected_from=None)
        if "redirect" in case:
            backend._pending_redirects[request] = case["redirect"]
        return SimpleNamespace(status=case["status"], request=request)

    backend._page.goto = AsyncMock(side_effect=goto)

    async def run():
        begin_browser_turn(PROMPT)
        set_browser_session(backend)
        return str(await BrowserOpenTool().execute(URL)), browser_host_scope()

    result, scope = asyncio.run(run())
    backend._page.goto.assert_awaited_once()
    backend._blank_page.assert_awaited_once()
    assert backend.page is None
    assert scope.page_observations[-1].outcome == "failed"
    assert "fictional" not in result and "Opened " not in result
    if "stop" in case:
        assert scope.handoff and "I stopped at" in result and case["stop"] in result
        return

    backend._page.content.assert_not_awaited()
    backend._page.inner_text.assert_not_awaited()
    assert is_page_fetch_failure_tool_message(result)
    assert result == (
        f'TOOL_ERROR: Could not fetch the page. {case["reason"]} '
        "Tell the user why. Do not invent content or claim completion."
    )
    record = classify_tool_result(
        "browser_open", result, source="browser_prefetch", outcome="failed", research_url=URL
    )
    assert record.status == "error"
    reply = finalize_turn_reply(
        PROMPT, "Done! The fictional catalog lists nine books.",
        tool_results=[record], page_observations=scope.page_observations,
    )
    assert "fictional" not in reply.lower() and "done" not in reply.lower()
    assert "couldn't fetch" in reply.lower() or "could not" in reply.lower()


def test_optional_timeout_type_only(monkeypatch):
    class FakeTimeout(Exception):
        pass

    monkeypatch.setitem(sys.modules, "playwright.async_api", SimpleNamespace(TimeoutError=FakeTimeout))
    assert _navigation_timeout(FakeTimeout())
    assert not _navigation_timeout(RuntimeError("timeout"))
