"""HEA-629: an address that only mentions a password or a payment can be read; one that is that step still stops."""

from __future__ import annotations

import asyncio

import pytest

from hearth_nb.browser.backend import FakeBrowserBackend, set_browser_backend_for_tests
from hearth_nb.browser.handoff import navigation_barrier
from hearth_nb.browser.runtime import begin_browser_turn, close_browser_turn_session
from hearth_nb.browser.tools import BrowserOpenTool

SITE = "https://guide.example"
ARTICLES = [
    "/wiki/Password", "/how-to-pay-less", "/blog/best-credit-card-2027", "/news/captcha-history",
    "/help/reset-your-password", "/guide/submit-a-claim", "/docs/two-factor", "/search?q=credit+card",
    "/blog/checkout-design-tips", "/how-to-sign-in", "/faq/booking-confirmation-emails",
]
STEPS = [
    "/login", "/account/sign-in", "/checkout", "/cart/checkout/", "/pay", "/payment", "/place-order", "/book-now",
    "/submit", "/confirm-booking", "/trip?action=confirm&booking=7", "/go?next=login", "/a?step=payment",
    "/form?action=submit", "/complete-checkout", "/proceed-to-checkout",
]


@pytest.fixture(autouse=True)
def _actions_on(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    set_browser_backend_for_tests(FakeBrowserBackend(fixtures={"guide.example": "<h1>Guide</h1><p>The answer is 42.</p>"}))
    yield
    set_browser_backend_for_tests(None)


def _open(url: str, request: str) -> str:
    async def run():
        begin_browser_turn(request.replace("PAGE", url))
        try:
            return str(await BrowserOpenTool().execute(url=url))
        finally:
            await close_browser_turn_session()

    return asyncio.run(run())


@pytest.mark.parametrize("path", ARTICLES)
def test_article_address_can_be_read(path):
    assert "The answer is 42." in _open(SITE + path, "Open PAGE and tell me the answer")


@pytest.mark.parametrize("path", STEPS)
def test_step_address_still_stops(path):
    result = _open(SITE + path, "Open PAGE and tell me the answer")
    assert "Manual step:" in result and "The answer is 42." not in result


@pytest.mark.parametrize("path", [path for path in ARTICLES if "wiki" in path or "pay" in path or "submit" in path])
def test_request_to_act_keeps_the_strict_rule(path):
    assert "Manual step:" in _open(SITE + path, "Open PAGE then click #go")


@pytest.mark.parametrize(("label", "stops"), [
    ("Check out", True), ("Sign in", True), ("Continue to login", True), ("Pay now", True), ("Proceed to checkout", True), ("Payment methods we take", False), ("Password tips", False),
])
def test_link_label_counts_only_when_it_is_the_step(label, stops):
    assert bool(navigation_barrier(SITE + "/page", label, reading=True)) is stops


def test_followed_link_that_changes_an_account_still_stops():
    assert navigation_barrier(SITE + "/unsubscribe/7", "Stop these emails", signed_in_profile=True, reading=True)
