"""The real gate and persisted claim guard synthetic live actions."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hearth_nb.browser.action_fixture import probe_action_confirm
from hearth_nb.browser.backend import BrowserPageState, PlaywrightBrowserBackend


@pytest.mark.parametrize("mode", ["undelivered", "delivered", "replay", "expired", "checked", "form_action", "egress"])
def test_confirmed_action_contract(mode):
    assert all(asyncio.run(probe_action_confirm(mode)).values())


def test_playwright_snapshot_revision_includes_live_checked_state(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    url = "https://actions.example/form"
    facts = {
        "url": url, "origin": "https://actions.example", "html": '<input type="checkbox" checked>',
        "tag": "form", "attrs": [["id", "form"]], "id": 1, "label": "", "href": None,
        "form": [url, "POST", [["terms", "on", True]]],
    }
    changed = deepcopy(facts)
    changed["form"][2][0][2] = False

    async def flow():
        evaluate = AsyncMock(side_effect=[facts, changed, changed])
        backend = PlaywrightBrowserBackend()
        backend._inert = True
        backend._page = SimpleNamespace(is_closed=lambda: False)
        backend.page = BrowserPageState(url)
        backend._action_doc = (SimpleNamespace(evaluate=evaluate), "document-id")
        first = await backend.action_snapshot("#form")
        second = await backend.action_snapshot("#form")
        assert first.elements == second.elements
        assert first.revision != second.revision
        assert not await backend.perform_action("submit", {"target": "#form"}, first)
        assert all("kind" not in call.args[1] for call in evaluate.await_args_list)

    asyncio.run(flow())
