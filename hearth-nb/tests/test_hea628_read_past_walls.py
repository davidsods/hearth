"""HEA-628: a sign-in box, CAPTCHA widget or pay button somewhere on a page doesn't stop Hearth from reading it."""

from __future__ import annotations

import asyncio

import pytest

from hearth_nb.browser.actions import _action_barrier
from hearth_nb.browser.backend import (
    BrowserPageState, FakeBrowserBackend, set_browser_backend_for_tests, visible_text_from_html,
)
from hearth_nb.browser.handoff import BOOKING, CAPTCHA, PASSWORD, PAYMENT, SIGN_IN, reading_barrier
from hearth_nb.browser.runtime import begin_browser_turn, browser_host_scope, browser_session, close_browser_turn_session
from hearth_nb.browser.scope import BrowserHostScope
from hearth_nb.browser.tools import BrowserFindLinksTool, BrowserOpenTool, BrowserReadTool

URL = "https://shop.example/lamp"
CONTENT = "<h1>Alder Lamp</h1><p>Price $24.50.</p><p>" + "Solid alder with a linen shade and a long cord. " * 16 + "</p>"
READ = f"Open {URL} and tell me the price"
WALLS = {
    "header-sign-in": ('<form action="/login" method="post"><input name="user"><input type="password"><button>Log in</button></form>', SIGN_IN),
    "hidden-pop-up": ('<div style="display:none"><form><input type="password"></form></div>', PASSWORD),
    "captcha-widget": ('<form><textarea name="m"></textarea><div class="g-recaptcha"></div></form>', CAPTCHA),
    "place-order": ('<form method="post"><button type="submit">Place order</button></form>', PAYMENT),
    "book-now": ('<form method="post"><button type="submit">Book now</button></form>', BOOKING),
}


@pytest.fixture(autouse=True)
def _actions_on(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    yield
    set_browser_backend_for_tests(None)


def _open(html: str, request: str = READ, url: str = URL, then=None):
    set_browser_backend_for_tests(FakeBrowserBackend(fixtures={"shop.example": html}))

    async def run():
        begin_browser_turn(request)
        browser_host_scope().tool_result_char_limit = 2400  # What a real chat uses.
        browser_host_scope().tool_results_truncated_inline = True
        try:
            result = await BrowserOpenTool().execute(url=url)
            extra = await then() if then else None
            return str(result), extra, browser_session()
        finally:
            await close_browser_turn_session()

    return asyncio.run(run())


@pytest.mark.parametrize(("wall", "step"), WALLS.values(), ids=WALLS)
@pytest.mark.parametrize("wall_first", [True, False])
def test_question_about_a_page_with_a_wall_on_it_gets_the_page(wall, step, wall_first):
    result, _, _ = _open(wall + CONTENT if wall_first else CONTENT + wall)
    assert "Price $24.50" in result and "I stopped at" not in result
    assert f"step only the user can do: {step}" in result


@pytest.mark.parametrize(("wall", "step"), WALLS.values(), ids=WALLS)
def test_every_action_on_that_page_still_stops(wall, step):
    html = CONTENT + wall
    page = BrowserPageState(url=URL, html=html, text=visible_text_from_html(html))
    for kind in ("click", "fill", "submit"):
        assert _action_barrier(kind, None, page) == step


@pytest.mark.parametrize("request_text", [
    f"Open {URL} and buy the lamp", f"Open {URL} and finish checking out", f"Open {URL} and sign in",
    f"Open {URL} then click #finish", f"Open {URL} and pay for it", f"Open {URL} and log me in",
    f"Open {URL} and book it for Friday", f'Open {URL} then fill #name with "Rowan Sample"',
])
def test_request_to_do_something_still_stops(request_text):
    assert "Manual step:" in _open(CONTENT + WALLS["place-order"][0], request_text)[0]


@pytest.mark.parametrize("html", [
    "<h1>Members</h1>" + WALLS["header-sign-in"][0], "<h1>Sign in to continue</h1>",
    '<h1>One more step</h1><div class="g-recaptcha"></div>',
])
def test_page_that_is_only_a_wall_still_stops(html):
    assert "Manual step:" in _open(html)[0]


def test_sign_in_address_still_stops_however_long_the_page_is():
    url = "https://shop.example/login"
    assert "Manual step: Sign in" in _open(CONTENT, f"Open {url} and tell me the price", url)[0]


def test_read_and_links_work_on_that_page():
    async def more():
        return str(await BrowserReadTool().execute()), str(await BrowserFindLinksTool().execute())

    links = "".join(f'<a href="/part/{n}">Spare part number {n}</a> ' for n in range(60))
    result, (read, found), _ = _open(CONTENT + links + WALLS["header-sign-in"][0], then=more)
    assert "Price $24.50" in read and "/part/1" in found
    # The note comes last, so it must fit in what the model is shown.
    assert "only the user can do" in result and "only the user can do" in read
    assert (len(result) <= 2400, len(read) <= 2400) == (True, True), (len(result), len(read))


def test_links_shown_above_the_note_can_be_followed(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_SITE_LINKS_ENABLED", "1")
    html = CONTENT + '<a href="https://shop.example/returns">Return policy</a>' + WALLS["header-sign-in"][0]
    set_browser_backend_for_tests(FakeBrowserBackend(fixtures={"shop.example": html}))

    async def run():
        scope = begin_browser_turn(f"Open {URL} and find the return policy") or browser_host_scope()
        try:
            result = str(await BrowserOpenTool().execute(url=URL))
            assert "Return policy: https://shop.example/returns" in result and "only the user can do" in result
            scope.confirm_link_listings([{"role": "tool", "name": "browser_open", "content": result}])
            return set(scope._shown)
        finally:
            await close_browser_turn_session()

    assert asyncio.run(run()) == {"https://shop.example/returns"}


def test_words_in_the_address_are_not_a_request():
    url = "https://shop.example/complete-guide-to-apply-finish"
    assert "Price $24.50" in _open(CONTENT + WALLS["header-sign-in"][0], f"Open {url} and tell me the price", url)[0]


def test_signed_in_pages_keep_the_full_stop():
    scope = BrowserHostScope(user_turn_text=READ)
    assert scope.reading
    scope.signed_in_profile = True
    assert not scope.reading
    html = CONTENT + WALLS["place-order"][0]
    assert reading_barrier(URL, html, visible_text_from_html(html), reading=scope.reading) == (PAYMENT, "")
