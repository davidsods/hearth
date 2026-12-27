"""HEA-594: a link Hearth chose not to open is explained, never called dead or unreachable."""

import asyncio

import pytest

from hearth_nb.action_verify import MSG_PAGE, MSG_WEB
from hearth_nb.browser.backend import FakeBrowserBackend
from hearth_nb.browser.evidence import (
    LINK_HOST_LIMIT, LINK_INSECURE, LINK_NOT_NAMED, LINK_NOT_REQUESTED, LINK_NOT_SHOWN, LINK_OTHER_SITE,
    LINK_STAY_ON_PAGE, PAGE_TIMEOUT, PageObservation,
)
from hearth_nb.browser.runtime import begin_browser_turn, browser_host_scope, set_browser_session
from hearth_nb.browser.scope import BrowserHostScope
from hearth_nb.browser.site_links import stay_on_page_requested
from hearth_nb.browser.tools import BrowserOpenTool
from hearth_nb.web_turn_reply import page_failure_reply
from test_hea416_general_browser import flags, run_turn  # noqa: F401

HOME, POLICY, OTHER = "https://site.example/", "https://site.example/returns", "https://partner.example/deals"
OPENED = PageObservation("browser_open", HOME, HOME, "text", 40)
REFUSED = PageObservation("browser_open", OTHER, None, "refused", failure=LINK_OTHER_SITE)
DEAD = "I couldn't load the partner deals page — it may be dead or unreachable, and I have no summary to share."


@pytest.fixture(autouse=True)
def site_links(flags, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HEARTH_NB_BROWSER_SITE_LINKS_ENABLED", "1")


def reason(prompt, url, *, page=HOME, links=(POLICY, OTHER), shown=True, hosts=()):
    scope = BrowserHostScope(user_turn_text=prompt)
    scope.note_page(page, links)
    if shown:
        scope.note_link_listing(page, links, "listing")
        scope.confirm_link_listings([{"role": "tool", "name": "browser_find_links", "content": "listing"}])
    scope._opened_hosts.update(hosts)
    assert not scope.may_open_url(url)[0]
    return scope.refusal_reason(url)


@pytest.mark.parametrize("prompt,url,options,expected", [
    (f"Open {HOME} and find the partner deals", OTHER, {}, LINK_OTHER_SITE),
    (f"Open {HOME} and find the return policy. Read this page only.", POLICY, {}, LINK_STAY_ON_PAGE),
    (f"Open {HOME} and find the return policy, but don’t follow links", POLICY, {}, LINK_STAY_ON_PAGE),
    (f"Open {HOME} and summarize it", POLICY, {}, LINK_NOT_REQUESTED),
    (f"Open {HOME} and find the return policy", HOME + "made-up", {}, LINK_NOT_SHOWN),
    (f"Open {HOME} and find the return policy", POLICY, {"shown": False}, LINK_NOT_SHOWN),
    (f"Open {HOME} and find the return policy", OTHER, {"page": "", "links": ()}, LINK_NOT_NAMED),
    (f"Open {HOME} and follow the first link", "http://partner.example/", {"links": ("http://partner.example/",)},
     LINK_INSECURE),
    (f"Open {HOME} and follow the first link", OTHER, {"hosts": ("a.example", "b.example", "c.example")},
     LINK_HOST_LIMIT),
])
def test_reason_matches_the_refusal(prompt, url, options, expected):
    assert reason(prompt, url, **options) == expected


@pytest.mark.parametrize("text,expected", [
    ("Don't open any links", True), ("Do not visit other pages", True), ("No links please", True),
    ("Don't buy anything, follow the links", False), ("Find the page about not smoking", False),
])
def test_stay_on_page_needs_words_that_say_so(text, expected):
    assert stay_on_page_requested(text) is expected


@pytest.mark.parametrize("prompt,expected", [
    (f"Use your browser to open {HOME} and find the return policy. Read this page only.", True),
    (f"Use your browser to open {HOME} and find the return policy, but don't follow links.", True),
    (f"Use your browser to open {HOME} and find the return policy.", False),
    (f"Use your browser to open {HOME}. Follow the links. Read them. Report back with the final heading.", False),
])
def test_the_model_is_told_up_front_to_stay_on_the_page(monkeypatch, prompt, expected):
    monkeypatch.setenv("HEARTH_NB_BROWSER_QWEN_ENTRY_ENABLED", "1")
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "qwen4:35b-a3b")
    _, _, messages, _ = run_turn(monkeypatch, FakeBrowserBackend(fixtures={HOME: "<h1>Shop</h1>"}), ["No."] * 3, prompt=prompt)
    hint = messages[0][-1]["content"]
    assert ("The user limited you to that page" in hint) is expected
    assert ("exact URL from the Links list" in hint) is expected


ONE_PAGE = f"Use your browser to open {HOME} and find the return policy. Read this page only."


def opened(prompt, text="Garden tools."):
    page = f'<h1>Shop</h1><p>{text}</p><a href="/returns">Return policy</a> <a href="{OTHER}">Deals</a>'

    async def run():
        begin_browser_turn(prompt)
        set_browser_session(FakeBrowserBackend(fixtures={HOME: page, POLICY: "<p>45 days</p>"}))
        return [str(await BrowserOpenTool().execute(url)) for url in (HOME, POLICY)], browser_host_scope()

    return asyncio.run(run())


def test_one_page_request_gets_the_real_links_but_cannot_open_them():
    (home, policy), scope = opened(ONE_PAGE)
    assert f"- Return policy: {POLICY}" in home and "Garden tools." in home
    assert LINK_STAY_ON_PAGE in policy and "45 days" not in policy
    assert scope.page_observations[0].link_count == 2


def test_site_requests_also_get_the_links_and_flag_off_does_not(monkeypatch):
    assert f"- Return policy: {POLICY}" in opened(f"Use your browser to open {HOME} and find the return policy.")[0][0]
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "0")
    assert "Links:" not in opened(ONE_PAGE)[0][0]


def test_the_link_list_never_pushes_a_page_over_the_result_limit(monkeypatch):
    for words in range(700, 800):
        text = "word " * words
        listed = opened(ONE_PAGE, text)[0][0]
        plain = opened(f"Open {HOME} and find the return policy", text)[0][0]
        assert len(listed) <= 4000 or len(plain) > 4000
        assert f": {POLICY}" in listed or "links omitted" in listed or len(plain) > 3950


def test_redirect_to_another_site_is_explained():
    scope = BrowserHostScope(user_turn_text=f"Open {HOME} and find the return policy")
    scope.note_page(HOME, [POLICY])
    scope.note_link_listing(HOME, [POLICY], "listing")
    scope.confirm_link_listings([{"role": "tool", "name": "browser_find_links", "content": "listing"}])
    assert scope.note_open(POLICY) is None and scope.allow_top_level_request(POLICY)
    assert not scope.allow_redirect_hop(POLICY, OTHER)
    assert scope.open_failure == LINK_OTHER_SITE


@pytest.mark.parametrize("reply", [MSG_WEB, MSG_PAGE, DEAD, "That page may be down."])
def test_reply_names_the_link_and_the_reason(reply):
    assert page_failure_reply(reply, [OPENED, REFUSED]) == f"I didn't open {OTHER}. {LINK_OTHER_SITE}"


@pytest.mark.parametrize("reply", [
    "The return policy is 45 days.",
    "I didn't open the Partner deals link because it leads to a different site.",
    "Prices are down this month.",
])
def test_real_answers_are_kept(reply):
    assert page_failure_reply(reply, [OPENED, REFUSED]) == reply


def test_a_refused_page_opened_later_is_not_reported():
    later = PageObservation("browser_open", OTHER, OTHER, "text", 40)
    assert page_failure_reply(MSG_WEB, [OPENED, REFUSED, later]) == MSG_WEB


def test_pages_that_failed_keep_their_message():
    failed = PageObservation("browser_open", POLICY, None, "failed", failure=PAGE_TIMEOUT)
    assert page_failure_reply(MSG_WEB, [failed]) == f"I couldn't open {POLICY}. {PAGE_TIMEOUT}"
    assert page_failure_reply(DEAD, [failed]) == DEAD
    assert page_failure_reply(MSG_WEB, [OPENED, failed]) == MSG_WEB
    both = page_failure_reply(MSG_WEB, [failed, REFUSED]).splitlines()
    assert both[0].startswith("I couldn't open") and both[1].startswith("I didn't open")
