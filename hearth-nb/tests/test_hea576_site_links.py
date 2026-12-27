"""HEA-576: an ordinary request may open links on the site the user named, and nowhere else."""

import asyncio

import pytest

from hearth_nb.browser.backend import BrowserPageState
from hearth_nb.browser.runtime import begin_browser_turn, browser_host_scope, set_browser_session
from hearth_nb.browser.scope import BrowserHostScope
from hearth_nb.browser.site_links import same_site, site_links_requested
from hearth_nb.browser.tools import BrowserOpenTool
from hearth_nb.turn_policy import route_turn

FLAG = "HEARTH_NB_BROWSER_SITE_LINKS_ENABLED"
HOME = "https://site.example/"
POLICY = "https://site.example/returns"
ASK = "Open https://site.example and find the return policy"


@pytest.fixture(autouse=True)
def flags(monkeypatch):
    for name in ("HEARTH_NB_BROWSER_ENABLED", "HEARTH_NB_BROWSER_ACTIONS_ENABLED", FLAG):
        monkeypatch.setenv(name, "1")


def on_page(prompt, *shown, page=HOME):
    scope = BrowserHostScope(user_turn_text=prompt)
    scope.note_page(page, shown)
    scope.note_link_listing(page, shown, "listing")
    scope.confirm_link_listings([{"role": "tool", "name": "browser_find_links", "content": "listing"}])
    return scope


@pytest.mark.parametrize("prompt", [
    ASK,
    "Use your browser to open https://site.example. Follow the pricing link and tell me the price of the team plan.",
    "Open https://site.example. Click through to the contact page and tell me the phone number.",
    "Go to https://site.example and tell me their opening hours",
    "What does https://site.example charge for shipping?",
    "Use your browser to open site.example and check the delivery times.",
])
def test_ordinary_request_opens_a_shown_link(prompt):
    assert site_links_requested(prompt)
    assert on_page(prompt, POLICY).may_open_url(POLICY) == (True, "site.example")


@pytest.mark.parametrize("prompt", [
    "Open https://site.example and find the return policy. Read this page only.",
    "Open https://site.example and find the return policy, but don't follow links.",
    "Open https://site.example and find the return policy without opening any links",
    "Find the return policy on https://site.example. Only read the home page.",
    "Open https://site.example and summarize it",
    "Open https://site.example and tell me the heading",
    "Open https://site.example and tell me what it says",
    "Open https://site.example and tell me the exhibit hours. Then click #large-text.",
    "> Open https://site.example and find the return policy",
    "Find the return policy",
])
def test_page_only_and_prohibited_requests_do_not(prompt):
    assert not site_links_requested(prompt)
    assert not on_page(prompt, POLICY).may_open_url(POLICY)[0]


@pytest.mark.parametrize("url", [
    "https://other.example/returns", "https://shop.site.example/returns", "http://site.example/returns",
    "https://site.example:8443/returns", "https://site.example.evil.example/returns",
])
def test_links_that_leave_the_site_are_refused(url):
    assert not on_page(ASK, url).may_open_url(url)[0]


def test_only_a_link_shown_on_the_current_page_is_allowed():
    assert not on_page(ASK).may_open_url(POLICY)[0]
    assert not on_page(ASK, POLICY).may_open_url(POLICY, method="POST")[0]
    assert not on_page(ASK, "https://other.example/a", page="https://other.example/").may_open_url(
        "https://other.example/a")[0]


def test_www_redirect_is_the_same_site():
    page, link = "https://www.site.example/", "https://www.site.example/returns"
    assert on_page(ASK, link, page=page).may_open_url(link)[0]
    assert same_site("http://site.example/", "https://www.site.example/")


def test_flag_off_and_signed_in_profile_keep_the_strict_rule(monkeypatch):
    scope = on_page(ASK, POLICY)
    scope.signed_in_profile = True
    assert not scope.may_open_url(POLICY)[0]
    monkeypatch.setenv(FLAG, "0")
    assert not on_page(ASK, POLICY).may_open_url(POLICY)[0]
    assert "browser_open" not in route_turn(ASK).tool_allowlist


@pytest.mark.parametrize("target,allowed", [
    ("https://site.example/policies/returns", True), ("https://other.example/returns", False),
])
def test_a_site_link_may_not_redirect_to_another_site(target, allowed):
    scope = on_page(ASK, POLICY)
    assert scope.note_open(POLICY) is None
    assert scope.allow_top_level_request(POLICY)
    assert scope.allow_redirect_hop(POLICY, target) is allowed


def test_request_without_the_word_browser_gets_the_browser():
    assert "browser_open" in route_turn(ASK).tool_allowlist
    assert "browser_open" not in route_turn("Summarize https://site.example").tool_allowlist


@pytest.mark.parametrize("url,label", [
    ("https://site.example/logout", "Bye"), ("https://site.example/a", "Delete account"),
    ("https://site.example/cart?action=add", "Lamp"), ("https://site.example/a", "Unsubscribe"),
])
def test_links_that_change_something_stop_the_turn(monkeypatch, url, label):
    class Session:
        page = BrowserPageState(HOME, html="", text="Home", links=((url, label),))

        async def open_url(self, *_args, **_kwargs):
            raise AssertionError("must not navigate")

    async def run():
        begin_browser_turn(ASK)
        set_browser_session(Session())
        scope = browser_host_scope()
        scope.note_page(HOME, [url])
        scope.note_link_listing(HOME, [url], "listing")
        scope.confirm_link_listings([{"role": "tool", "name": "browser_find_links", "content": "listing"}])
        assert scope.may_open_url(url)[0]
        result = await BrowserOpenTool().execute(url)
        assert result.is_error and scope.handoff

    asyncio.run(run())
