"""HEA-416: a page can never send the browser to a private address. The user still can."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hearth_nb.browser import private_hosts
from hearth_nb.browser.evidence import LINK_PRIVATE
from hearth_nb.browser.private_hosts import host_reach
from hearth_nb.browser.route_policy import dispatch_browser_route
from hearth_nb.browser.scope import BrowserHostScope
from test_hea416_general_browser import flags  # noqa: F401

START = "https://example.com/a"
PRIVATE = [
    "https://192.168.1.1/admin", "https://10.0.0.5/", "https://127.0.0.1:8443/", "https://localhost/", "https://router.local/",
    "https://169.254.169.254/latest", "https://100.64.0.1/", "https://[::1]/", "https://[fd00::1]/", "https://[::ffff:192.168.1.1]/",
]


def opened(prompt=f"Open {START} and follow the first link"):
    scope = BrowserHostScope(user_turn_text=prompt)
    assert scope.note_open(START) is None and scope.allow_top_level_request(START)
    return scope


@pytest.mark.parametrize("actions", ["0", "1"])
@pytest.mark.parametrize("target", PRIVATE)
def test_redirects_and_links_to_private_addresses_are_refused(flags, monkeypatch, target, actions):  # noqa: F811
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", actions)
    scope = opened()
    assert not scope.allow_redirect_hop(START, target) and scope.open_failure == LINK_PRIVATE
    scope = opened()
    scope.note_page(START, [target])
    scope.note_link_listing(START, [target], "listing")
    scope.confirm_link_listings([{"role": "tool", "name": "browser_find_links", "content": "listing"}])
    assert scope.is_followed_link(target) and not scope.may_open_url(target)[0]
    assert scope.refusal_reason(target) == LINK_PRIVATE


@pytest.mark.parametrize("target", PRIVATE)
def test_the_user_can_still_name_a_private_address(flags, target):  # noqa: F811
    assert BrowserHostScope(user_turn_text=f"Open {target}").note_open(target) is None


@pytest.mark.parametrize("addresses, reach", [
    (["93.184.216.34"], "public"), (["192.168.1.1"], "private"), (["93.184.216.34", "10.0.0.1"], "private"),
    (["fe80::1%en0"], "private"), ([], "unknown"), (OSError(), "unknown"),
])
def test_names_are_judged_by_every_address_they_resolve_to(monkeypatch, addresses, reach):
    monkeypatch.setattr(private_hosts, "resolve_host", Mock(side_effect=[addresses]))
    assert asyncio.run(host_reach("shop.example")) == reach


def request(url, *, prompt, main=True, addresses=("192.168.1.1",), monkeypatch):
    monkeypatch.setattr(private_hosts, "resolve_host", lambda host: list(addresses))
    scope = BrowserHostScope(user_turn_text=prompt)
    frame = SimpleNamespace(parent_frame=None)
    if main:
        scope._nav_url = url
    else:
        scope._document_url, scope._nav_host = url, "cdn.example"  # The page itself was reached by a redirect.
    req = Mock(url=url, frame=frame, resource_type="document" if main else "image", method="GET", headers={})
    req.is_navigation_request.return_value = main
    response = SimpleNamespace(status=200, headers={}, dispose=AsyncMock())
    route = SimpleNamespace(fetch=AsyncMock(return_value=response), fulfill=AsyncMock(), abort=AsyncMock())
    asyncio.run(dispatch_browser_route(
        route, req, scope=scope, tool="browser_open", navigation_frame=frame, record_redirect=Mock(), primary_frame=frame,
    ))
    return route, scope


@pytest.mark.parametrize("main", [True, False])
def test_public_name_on_a_private_address_is_never_fetched(flags, monkeypatch, main):  # noqa: F811
    route, scope = request("https://cdn.example/x", prompt=f"Open {START}", main=main, monkeypatch=monkeypatch)
    assert not route.fetch.await_count and route.abort.await_count == 1
    assert scope.open_failure == (LINK_PRIVATE if main else "")
    route, _ = request("https://cdn.example/x", prompt=f"Open {START}", main=main, addresses=["93.184.216.34"], monkeypatch=monkeypatch)
    assert route.fetch.await_count == 1


def test_a_named_site_is_not_looked_up(flags, monkeypatch):  # noqa: F811
    route, _ = request("https://wiki.example/x", prompt="Open https://wiki.example/x", monkeypatch=monkeypatch)
    assert route.fetch.await_count == 1


def test_the_proxy_does_the_lookup_when_it_is_on(monkeypatch):
    monkeypatch.setattr(private_hosts, "egress_http_proxy_url", lambda: "http://127.0.0.1:18443")
    monkeypatch.setattr(private_hosts, "resolve_host", Mock(side_effect=AssertionError))
    assert asyncio.run(host_reach("shop.example")) == "public" and asyncio.run(host_reach("192.168.1.1")) == "private"
