"""Regression tests for browser page recovery and read-only snapshots."""

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from hearth_nb.browser.backend import BrowserPageState, FakeBrowserBackend, PlaywrightBrowserBackend
from hearth_nb.browser.runtime import begin_browser_turn, browser_host_scope, set_browser_session
from hearth_nb.browser.tools import BrowserOpenTool, BrowserReadTool
from hearth_nb.web_search_runtime import page_fetch_failed_tool_message


@pytest.mark.parametrize("same_url", [True, False], ids=["same-normalized-url", "different-query"])
def test_read_recovery_resolves_only_the_matching_open_failure(monkeypatch, same_url):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    base_url = "https://browser.example/catalog"
    url = f"{base_url}?view=initial"
    failed_url = f"{url}#details" if same_url else f"{base_url}?view=other"
    backend = FakeBrowserBackend(fixtures={base_url: "<p>Materials catalog</p>"})
    fake_open = backend.open_url

    async def fail_open(url, *, tool, scope):
        if tool == "browser_open" and url == failed_url:
            return page_fetch_failed_tool_message(url)
        return await fake_open(url, tool=tool, scope=scope)

    async def run():
        begin_browser_turn(f"Open {url} and {failed_url}.")
        scope = browser_host_scope()
        assert scope is not None
        set_browser_session(backend)

        opener = BrowserOpenTool()
        assert "Materials catalog" in await opener.execute(url)
        assert backend.page is not None and backend.page.url == url
        open_url = AsyncMock(side_effect=fail_open)
        monkeypatch.setattr(backend, "open_url", open_url)

        assert "I could not open" in await opener.execute(failed_url)
        failure = scope.incomplete_reply()
        if same_url:
            assert failure.startswith(f"I could not open {base_url}.")
        else:
            assert re.search(rf"^I could not open page 1 \(ref [a-f0-9]{{12}}\) at {re.escape(base_url)}\.$",
                             failure, re.MULTILINE)
        assert "?view=" not in failure
        assert backend.page is None

        restored = await BrowserReadTool().execute()
        assert "Materials catalog" in restored
        assert "?view=" not in restored
        assert backend.page is not None and backend.page.url == url
        assert open_url.await_args_list == [
            call(failed_url, tool="browser_open", scope=scope),
            call(url, tool="browser_read", scope=scope),
        ]
        assert scope.incomplete_reply() == ("" if same_url else failure)
        if not same_url:
            assert "Materials catalog" in await opener.execute(f"{url}#details")
            assert scope.incomplete_reply() == failure
            assert "Materials catalog" in await opener.execute(f"{failed_url}#details")
            assert scope.incomplete_reply() == ""

    asyncio.run(run())


def test_read_only_browser_reads_cached_snapshot_after_tab_closes(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "0")
    url = "https://browser.example/catalog"
    snapshot = BrowserPageState(url=url, text="Cached materials catalog.")
    backend = PlaywrightBrowserBackend()
    backend.page = snapshot
    backend._page = SimpleNamespace(is_closed=lambda: True)
    open_url = AsyncMock()
    monkeypatch.setattr(backend, "open_url", open_url)

    async def run():
        begin_browser_turn(f"Open {url}.")
        scope = browser_host_scope()
        assert scope is not None
        scope.note_page(url, ())
        set_browser_session(backend)
        return await BrowserReadTool().execute()

    result = asyncio.run(run())
    assert "Cached materials catalog." in result
    assert backend.page is snapshot
    open_url.assert_not_awaited()
