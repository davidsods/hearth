"""The real gate and persisted claim guard synthetic live actions."""

import asyncio
import json
import shutil
import subprocess
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hearth_nb_dev.eval.action_fixture import probe_action_confirm
from hearth_nb.browser.backend import BrowserPageState, PlaywrightBrowserBackend, _ACTION_DOM
from hearth_nb.browser.scope import BrowserHostScope


@pytest.mark.parametrize("mode", ["undelivered", "delivered", "replay", "expired", "checked", "form_action", "egress"])
def test_confirmed_action_contract(mode):
    assert all(asyncio.run(probe_action_confirm(mode)).values())


def test_playwright_snapshot_revision_includes_live_checked_state(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    url = "https://actions.example/form"
    facts = {
        "page": url, "origin": "https://actions.example", "html": '<input type="checkbox" checked>',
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


def test_standalone_radio_peer_change_invalidates_revision(monkeypatch):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to evaluate the synthetic document")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    script = f"const snapshot = {_ACTION_DOM};\n" + """
        const radio = (name, checked) => ({type: 'radio', name, checked, localName: 'input', attributes: [], closest: () => null});
        const target = radio('choice', false), first = radio('choice', true), second = radio('choice', false);
        const other = radio('other', true), inForm = {...radio('choice', true), form: {}};
        const location = {origin: 'https://actions.example'};
        const document = {
            URL: location.origin + '/form', baseURI: location.origin,
            documentElement: {outerHTML: '<input id="target" type="radio" name="choice">'},
            querySelectorAll: selector => selector === '#target' ? [target] : [target, first, second, other, inForm],
        };
        const args = {target: '#target'};
        const before = snapshot(document, args);
        other.checked = false;
        inForm.checked = false;
        const unrelated = snapshot(document, args);
        first.checked = false;
        second.checked = true;
        console.log(JSON.stringify([before, unrelated, snapshot(document, args)]));
    """
    before, unrelated, changed = json.loads(subprocess.check_output([node, "-e", script], text=True))
    assert before == unrelated
    assert before["checked"] is changed["checked"] is False
    assert before["html"] == changed["html"]

    async def flow():
        evaluate = AsyncMock(side_effect=[before, changed, changed])
        backend = PlaywrightBrowserBackend()
        backend._inert = True
        backend._page = SimpleNamespace(is_closed=lambda: False)
        backend.page = BrowserPageState(before["page"])
        backend._action_doc = (SimpleNamespace(evaluate=evaluate), "document-id")
        first = await backend.action_snapshot("#target")
        second = await backend.action_snapshot("#target")
        assert first.elements == second.elements and first.revision != second.revision
        assert await backend.perform_action("click", {"target": "#target"}, first) is False
        assert all("kind" not in call.args[1] for call in evaluate.await_args_list)

    asyncio.run(flow())


@pytest.mark.parametrize("control", ["fill", "checkbox", "radio"])
def test_page_mutation_requires_active_grant_and_cannot_use_read_scope(control, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    url = "https://actions.example/form"
    events = []

    @contextmanager
    def grant(host):
        assert host == "actions.example"
        events.append("opened")
        try:
            yield "unused-proxy"
        finally:
            events.append("closed")

    monkeypatch.setattr("hearth_nb.egress_proxy_client.browser_action_proxy", grant)

    async def flow():
        backend = PlaywrightBrowserBackend()
        backend._inert = True
        backend._page = SimpleNamespace(is_closed=lambda: False)
        backend.page = BrowserPageState(url)
        backend._scope = BrowserHostScope(user_turn_text=f"Open {url} and https://another.example")
        backend._context = SimpleNamespace(route=AsyncMock(), route_web_socket=AsyncMock())
        await backend._install_route_policy()
        route_callback = backend._context.route.await_args.args[1]
        facts = {"page": url, "html": '<input id="target">', "tag": "input", "attrs": [["type", control]],
                 "label": "", "href": None, "form": None}

        async def evaluate(script, args):
            if "kind" not in args:
                return facts
            assert events == ["opened"]
            events.append("mutated")
            for host in ("actions.example", "another.example"):
                route = SimpleNamespace(fetch=AsyncMock(), abort=AsyncMock())
                request = SimpleNamespace(url=f"https://{host}/style.css", method="GET",
                                          resource_type="stylesheet", is_navigation_request=lambda: False)
                await route_callback(route, request)
                route.abort.assert_awaited_once_with("blockedbyclient")
                route.fetch.assert_not_awaited()
            return True

        backend._action_doc = (SimpleNamespace(evaluate=evaluate), "document-id")
        snapshot = await backend.action_snapshot("#target")
        args = {"target": "#target", "value": "sample"} if control == "fill" else {"target": "#target"}
        assert await backend.perform_action("fill" if control == "fill" else "click", args, snapshot)
        assert events == ["opened", "mutated", "closed"]
        assert backend._scope is None

    asyncio.run(flow())
