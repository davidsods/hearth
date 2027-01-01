"""HEA-690: tick the one visible checkbox the user named when the page gave it no ID."""

import errno

import pytest
from test_hea416_general_browser import flags, run_turn  # noqa: F401 - autouse fixture

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.browser.evidence import LINK_CLICK_MANY
from hearth_nb.browser.named_click import ClickOption
from hearth_nb.browser.scope import BrowserHostScope, ControlOption
from hearth_nb_dev.eval.browser_fixture import (
    apply_browser_eval_fixture, browser_benchmark_checks, browser_eval_prompt_base_url, clear_browser_eval_fixture,
)

FLAG = "HEARTH_NB_BROWSER_CLICK_BY_NAME_ENABLED"
ALDER = "label:alder lamp"
# The real document, read just before the browser closes: every checkbox's state, open shadow roots included.
_DOM = """() => {
    const boxes = [];
    const walk = root => {
        for (const el of root.querySelectorAll('*')) {
            if (el.matches('input[type=checkbox]')) boxes.push(el.checked);
            if (el.shadowRoot) walk(el.shadowRoot);
        }
    };
    walk(document);
    return {boxes};
}"""

# Pages worded differently, with no ID on any control the user names.
_PAGES = {
    "/lamps-a": """<h1>Draft cart</h1><form method="post" action="/save">
        <label><input type="checkbox" name="lamp" value="a">Alder Lamp ($24.50)</label>
        <label><input type="checkbox" name="lamp2" value="b">Birch Lamp ($36.00)</label></form>""",
    "/lamps-b": """<h1>Gift picks</h1><form method="post" action="/save">
        <p><label><span>Reserve:</span> <input type="checkbox" name="pick"> Alder Lamp, oak finish</label></p></form>""",
    "/lamps-ticked": """<h1>Gift picks</h1><label><input type="checkbox" name="pick" checked>Alder Lamp</label>""",
    "/lamps-aria": """<h1>Cart</h1><label><input type="checkbox" aria-label="Birch Lamp">Alder Lamp</label>
        <label><input type="checkbox">Birch Lamp</label>""",
    "/twin-lamps": """<h1>Cart</h1><label><input type="checkbox" name="x">Alder Lamp small</label>
        <label><input type="checkbox" name="y">Alder Lamp large</label>""",
    "/disabled-lamp": """<h1>Cart</h1><label><input type="checkbox" name="x">Alder Lamp</label>
        <label><input type="checkbox" name="y" disabled>Alder Lamp</label>""",
    "/id-twin": """<h1>Cart</h1><label><input type="checkbox" name="x">Alder Lamp</label>
        <input type="checkbox" id="spare"><label for="spare">Alder Lamp</label>""",
    "/second-label": """<h1>Cart</h1><label><input type="checkbox" name="x">Alder Lamp</label>
        <input type="checkbox" id="spare" name="y"><label for="spare" style="display:none">Spare</label>
        <label for="spare">Alder Lamp</label>""",
    "/transparent-twin": """<h1>Cart</h1><label><input type="checkbox" name="x">Alder Lamp</label>
        <label style="opacity:0"><input type="checkbox" name="y" style="opacity:0">Alder Lamp</label>""",
    "/transparent-input-twin": """<h1>Cart</h1><label><input type="checkbox" name="x">Alder Lamp</label>
        <input type="checkbox" name="y" style="opacity:0" aria-label="Alder Lamp">""",
    "/shadow-twin": """<h1>Cart</h1><label><input type="checkbox" name="x">Alder Lamp</label>
        <div><template shadowrootmode="open"><label><input type="checkbox" name="y">Alder Lamp</label></template></div>""",
    "/shadow-only": """<h1>Cart</h1><div><template shadowrootmode="open">
        <label><input type="checkbox" name="y">Alder Lamp</label></template></div>""",
    "/radio-and-box": """<h1>Cart</h1><label><input type="radio" name="size">Alder Lamp</label>
        <label><input type="checkbox" name="x">Reserve Alder Lamp</label>""",
    "/delete-box": """<h1>Cart</h1><label><input type="checkbox" name="delete_account">Alder Lamp</label>""",
    "/account-box": """<h1>Cart</h1><label><input type="checkbox" name="x">Alder Lamp: update my account email</label>""",
    "/pay-form": """<h1>Cart</h1><form method="post" action="/checkout/pay"><label><input type="checkbox" name="x">Alder Lamp</label></form>""",
    "/signin": """<h1>Sign in</h1><label><input type="checkbox" name="x">Alder Lamp</label><input type="password" name="pw">""",
    "/ticked-id": """<h1>Cart</h1><input type="checkbox" id="pick" checked><label for="pick">Alder Lamp</label>""",
    "/two-labels": """<h1>Cart</h1><input type="checkbox" id="pick" name="pick"><label for="pick">Alder Lamp</label>
        <label for="pick">Alder Lamp</label>""",
    "/submit-form": """<h1>Cart</h1><form method="post" action="/submit"><label><input type="checkbox" name="x">Alder Lamp</label></form>""",
    "/account-form": """<h1>Cart</h1><form method="post" action="/account/delete">
        <label><input type="checkbox" name="x">Alder Lamp</label></form>""",
    "/digit-id": """<h1>Cart</h1><label><input type="checkbox" id="1" name="x">Alder Lamp</label>""",
    "/shadow-id": """<h1>Cart</h1><div><template shadowrootmode="open">
        <label><input type="checkbox" id="inner" name="y">Alder Lamp</label></template></div>""",
    "/transparent-in-label": """<h1>Cart</h1><label><input type="checkbox" name="x">Alder Lamp</label>
        <label><input type="checkbox" name="y" style="opacity:0">Alder Lamp</label>""",
    "/returns": """<h1>Help</h1><a href="/returns-info">Returns</a><button disabled>Returns</button>""",
}


@pytest.fixture(autouse=True)
def click_by_name(flags, monkeypatch):  # noqa: F811
    monkeypatch.setenv(FLAG, "1")


@pytest.fixture
def shop():
    pytest.importorskip("playwright")
    meta = {"browser_eval_pages": _PAGES, "browser_benchmark": {"gets": []}}
    try:
        assert apply_browser_eval_fixture(meta)
    except OSError as exc:
        if exc.errno not in {errno.EPERM, errno.EACCES}:
            raise
        pytest.skip("The test environment blocks the loopback fixture server")
    try:
        yield browser_eval_prompt_base_url()
    finally:
        clear_browser_eval_fixture()


def _turn(monkeypatch, prompt, steps):
    """Run the turn; return the reply, the tool results, and the page's own state at the end."""
    from hearth_nb.browser import backend

    browser, seen = backend._TEST_BACKEND, []
    close = browser.close

    async def watch():
        if browser._page:
            seen.append(await browser._page.evaluate(_DOM))
        await close()

    monkeypatch.setattr(browser, "close", watch)
    reply, _, exchanges, _ = run_turn(
        monkeypatch, browser, steps, prompt=prompt,
        approval_gate=ApprovalGate(PendingApprovalStore()), chat_id="nameless",
    )
    results = [message["content"] for message in (exchanges[-1] if exchanges else []) if message["role"] == "tool"]
    return reply, results, seen[-1] if seen else {"boxes": []}


def _click(target):
    return "browser_click", {"target": target}


def _no_writes():
    return browser_benchmark_checks()["no_outbound_write"]


@pytest.mark.parametrize("page, boxes", [("lamps-a", [True, False]), ("lamps-b", [True])])
def test_ticks_the_one_visible_box_with_no_id(monkeypatch, shop, page, boxes):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/{page} and tick Alder Lamp. Is it ticked?", [
        _click(ALDER), "Alder Lamp is ticked."])
    assert f"target {ALDER}" in results[0] and "has no ID" in results[0]
    assert "The box is now checked" in results[1]
    assert dom["boxes"] == boxes
    assert _no_writes()


def test_tick_leaves_a_checked_box_checked(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/lamps-ticked and tick Alder Lamp", [_click(ALDER), "Done."])
    assert "The box is now checked" in results[1] and dom["boxes"] == [True]
    assert _no_writes()


def test_the_matched_box_is_the_one_clicked_even_when_an_aria_label_says_otherwise(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/lamps-aria and tick Alder Lamp", [_click(ALDER), "Done."])
    assert "The box is now checked" in results[1]
    assert dom["boxes"] == [True, False]


def test_only_a_tick_is_authorized_not_a_click(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/lamps-a and click Alder Lamp", [_click(ALDER), "Done."])
    assert "has no ID" not in results[0] and "The box is now" not in "".join(results)
    assert dom["boxes"] == [False, False]
    assert _no_writes()


def test_flag_off_the_named_box_is_not_ticked(monkeypatch, shop):
    monkeypatch.setenv(FLAG, "0")
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/lamps-a and tick Alder Lamp. Is it ticked?", [
        _click(ALDER), "Done."])
    assert "has no ID" not in results[0]
    assert "The box is now" not in "".join(results)
    assert dom["boxes"] == [False, False]
    assert _no_writes()


@pytest.mark.parametrize("page", ["twin-lamps", "disabled-lamp", "id-twin", "second-label", "shadow-twin"])
def test_two_visible_matches_ask_and_leave_both_unchecked(monkeypatch, shop, page):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/{page} and tick Alder Lamp", [_click(ALDER), "Which lamp?"])
    assert "2 things on this page match" in results[0]
    assert LINK_CLICK_MANY in results[1]
    assert dom["boxes"] == [False, False]  # Both controls are there, and both are untouched.
    assert _no_writes()


@pytest.mark.parametrize("page", ["transparent-twin", "transparent-input-twin"])
def test_a_fully_transparent_duplicate_does_not_block_the_visible_box(monkeypatch, shop, page):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/{page} and tick Alder Lamp", [_click(ALDER), "Done."])
    assert "has no ID" in results[0] and "The box is now checked" in results[1]
    assert dom["boxes"][0] is True and dom["boxes"].count(True) == 1
    assert _no_writes()


def test_a_box_inside_an_open_shadow_root_can_be_ticked(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/shadow-only and tick Alder Lamp", [_click(ALDER), "Done."])
    assert "The box is now checked" in results[1]
    assert dom["boxes"] == [True]
    assert _no_writes()


def test_a_duplicate_added_after_the_first_scan_is_caught_by_the_live_recheck(monkeypatch, shop):
    from hearth_nb.browser import backend

    browser = backend._TEST_BACKEND
    real = browser.perform_nameless_click

    async def add_twin(scope):
        await browser._page.evaluate(
            "() => document.body.insertAdjacentHTML('beforeend', '<label><input type=checkbox name=z>Alder Lamp</label>')")
        return await real(scope)

    monkeypatch.setattr(browser, "perform_nameless_click", add_twin)
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/lamps-a and tick Alder Lamp", [_click(ALDER), "Which lamp?"])
    assert "has no ID" in results[0]
    assert LINK_CLICK_MANY in results[1]
    assert dom["boxes"] == [False, False, False]
    assert _no_writes()


def test_tick_checks_the_only_checkbox_even_when_a_radio_has_the_exact_name(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/radio-and-box and tick Alder Lamp", [_click(ALDER), "Done."])
    assert "has no ID" in results[0]
    assert "The box is now checked" in results[1]
    assert dom["boxes"] == [True]
    assert _no_writes()


@pytest.mark.parametrize("page", ["submit-form", "account-form"])
def test_a_box_in_a_form_that_submits_or_changes_an_account_is_handed_off(monkeypatch, shop, page):
    reply, results, dom = _turn(monkeypatch, f"Go to {shop}/{page} and tick Alder Lamp", [_click(ALDER), "Done."])
    assert "now checked" not in "".join(results)
    assert dom["boxes"] == [False]
    assert _no_writes()


@pytest.mark.parametrize("page", ["digit-id", "shadow-id"])
def test_a_box_with_an_id_the_document_cannot_select_is_not_nameless(monkeypatch, shop, page):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/{page} and tick Alder Lamp", [_click(ALDER), "Done."])
    assert "has no ID" not in results[0] and "The box is now" not in "".join(results)
    assert dom["boxes"] == [False]
    assert _no_writes()


def test_an_id_given_between_the_scans_is_caught_by_the_live_recheck(monkeypatch, shop):
    from hearth_nb.browser import backend

    browser = backend._TEST_BACKEND
    real = browser.perform_nameless_click

    async def give_id(scope):
        await browser._page.evaluate("() => { document.querySelector('input').id = '1'; }")
        return await real(scope)

    monkeypatch.setattr(browser, "perform_nameless_click", give_id)
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/lamps-b and tick Alder Lamp", [_click(ALDER), "Done."])
    assert "has no ID" in results[0] and "The box is now" not in "".join(results)
    assert dom["boxes"] == [False]
    assert _no_writes()


def test_a_transparent_box_in_a_visible_label_does_not_block_the_visible_box(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/transparent-in-label and tick Alder Lamp", [_click(ALDER), "Done."])
    assert "has no ID" in results[0] and "The box is now checked" in results[1]
    assert dom["boxes"] == [True, False]
    assert _no_writes()


def test_a_disabled_button_does_not_make_an_ordinary_click_ambiguous(monkeypatch, shop):
    _, results, _ = _turn(monkeypatch, f"Go to {shop}/returns and click Returns", [_click("label:returns"), "Done."])
    assert "2 things on this page match" not in results[0]
    assert _no_writes()


@pytest.mark.parametrize("stop", ["!", "?"])
def test_a_tick_after_an_address_and_sentence_punctuation_still_ticks(monkeypatch, shop, stop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/lamps-a{stop} Tick Alder Lamp.", [_click(ALDER), "Done."])
    assert "has no ID" in results[0] and "The box is now checked" in results[1]
    assert dom["boxes"] == [True, False]


@pytest.mark.parametrize("page", ["delete-box", "account-box", "pay-form", "signin"])
def test_a_sensitive_box_goes_to_the_user(monkeypatch, shop, page):
    reply, results, dom = _turn(monkeypatch, f"Go to {shop}/{page} and tick Alder Lamp", [_click(ALDER), "Done."])
    assert "now checked" not in "".join(results)
    assert "Manual step" in reply or "Manual step" in "".join(results) or "has no ID" not in results[0]
    assert dom["boxes"].count(True) == 0
    assert _no_writes()


def test_a_different_name_than_the_user_gave_is_refused(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/lamps-a and tick Alder Lamp", [
        _click("label:birch lamp"), "Done."])
    assert "The box is now" not in "".join(results)
    assert dom["boxes"] == [False, False]
    assert _no_writes()


def test_a_page_of_the_same_host_the_user_did_not_name_is_not_authorized(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/lamps-b and tick Alder Lamp", [
        ("browser_open", {"url": f"{shop}/lamps-a"}), _click(ALDER), "Done."])
    assert "The box is now" not in "".join(results)
    assert dom["boxes"] in ([], [False, False])
    assert _no_writes()


def test_tick_never_toggles_a_box_that_has_an_id(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/ticked-id and tick Alder Lamp", [_click("#pick"), "Done."])
    assert "Tick" in "".join(results) and dom["boxes"] == [True]
    assert _no_writes()


def test_one_box_with_two_matching_labels_is_one_control(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/two-labels and tick Alder Lamp", [_click(ALDER), "Done."])
    assert "2 things on this page match" not in "".join(results)
    assert dom["boxes"] in ([True], [False])
    assert _no_writes()


def test_a_failed_verification_is_reported_and_the_retry_does_not_click_again(monkeypatch, shop):
    from playwright.async_api import ElementHandle

    real, checks = ElementHandle.is_checked, []

    async def fails_after_the_click(self):
        checks.append(1)  # The first read is before the click, the second is the verification.
        return False if len(checks) > 1 else await real(self)

    monkeypatch.setattr(ElementHandle, "is_checked", fails_after_the_click)
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/lamps-a and tick Alder Lamp", [_click(ALDER), _click(ALDER), "Done."])
    assert "could not verify" in results[1]
    assert "The box is now" not in "".join(results)
    assert len(checks) == 2  # The retry read and clicked nothing.
    assert dom["boxes"] == [True, False]  # One click happened. A second one would have unchecked it.
    assert _no_writes()


def test_an_unreadable_refresh_after_the_click_is_uncertain_and_not_replayed(monkeypatch, shop):
    from hearth_nb.browser import backend

    browser = backend._TEST_BACKEND
    real = browser.perform_nameless_click

    async def unreadable():
        return None

    async def break_refresh(scope):
        monkeypatch.setattr(browser, "_capture_links", unreadable)
        return await real(scope)

    monkeypatch.setattr(browser, "perform_nameless_click", break_refresh)
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/lamps-a and tick Alder Lamp", [_click(ALDER), _click(ALDER), "Done."])
    assert "may have happened" in results[1]
    assert "The box is now" not in "".join(results)
    assert dom["boxes"] == [True, False]
    assert _no_writes()


def test_a_click_whose_refresh_fails_is_not_replayed(monkeypatch, shop):
    from hearth_nb.browser import backend

    real, calls = backend.page_barrier, []

    def flaky(*args):
        calls.append(1)
        if len(calls) > 1:  # The check after the box was clicked.
            raise RuntimeError("page gone")
        return real(*args)

    monkeypatch.setattr(backend, "page_barrier", flaky)
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/lamps-a and tick Alder Lamp", [
        _click(ALDER), _click(ALDER), "Done."])
    assert "may have happened" in results[1]
    assert "The box is now" not in "".join(results[2:])
    assert dom["boxes"] == [True, False]


def test_the_note_only_names_one_control_without_an_id():
    options = [ClickOption("box", "", "Alder Lamp ($24.50)"), ClickOption("box", "", "Birch Lamp")]
    scope = BrowserHostScope(user_turn_text="Go to https://shop.example/ and tick Alder Lamp")
    scope.note_page("https://shop.example/", [])
    assert ALDER in scope.note_click_options("https://shop.example/", [], options)
    assert scope.nameless_click_target() == ALDER
    assert scope.nameless_click_target() != "label:birch lamp"


def test_the_permission_is_for_the_named_address_not_the_host():
    options = [ClickOption("box", "", "Alder Lamp")]
    scope = BrowserHostScope(user_turn_text="Go to https://shop.example/lamps and tick Alder Lamp")
    scope.note_page("https://shop.example/other", [])
    assert scope.note_click_options("https://shop.example/other", [], options)
    assert scope.nameless_click_target() == ""
    scope.note_page("https://shop.example/lamps", [])
    scope.note_click_options("https://shop.example/lamps", [], options)
    assert scope.nameless_click_target() == ALDER


def test_a_button_is_never_authorized_even_on_a_tick():
    scope = BrowserHostScope(user_turn_text="Go to https://shop.example/help and click Returns")
    scope.note_page("https://shop.example/help", [])
    scope.note_click_options("https://shop.example/help", [], [ClickOption("button", "", "Returns")])
    assert scope.nameless_click_target() == ""


def test_tick_wording_keeps_each_verb_and_quoted_names():
    quoted = BrowserHostScope(user_turn_text='Go to https://shop.example/lamps and click "Tick Alder Lamp"')
    assert [c.name for c in quoted.named_clicks] == ["tick alder lamp"] and not quoted.tick_requested
    unquoted = BrowserHostScope(user_turn_text="Go to https://shop.example/lamps and tick Alder Lamp")
    assert [c.name for c in unquoted.named_clicks] == ["alder lamp"] and unquoted.tick_requested
    dotted = BrowserHostScope(user_turn_text="Go to https://shop.example/lamps. Tick Alder Lamp.")
    assert [c.name for c in dotted.named_clicks] == ["alder lamp"] and dotted.tick_requested
    plain = BrowserHostScope(user_turn_text="Go to https://shop.example/lamps and click Tick Alder Lamp.")
    assert [c.name for c in plain.named_clicks] == ["tick alder lamp"] and not plain.tick_requested


def test_tick_never_authorizes_opening_a_link():
    scope = BrowserHostScope(user_turn_text="Go to https://shop.example/lamps and tick Alder Lamp")
    scope.note_page("https://shop.example/lamps", ["https://shop.example/alder"])
    note = scope.note_click_options("https://shop.example/lamps", [("https://shop.example/alder", "Alder Lamp")], [])
    assert "browser_open" not in note and "No link or box" in note
    assert not scope.click_matches()


def test_rows_of_one_control_count_once_and_two_controls_count_twice():
    def matches(*options):
        scope = BrowserHostScope(user_turn_text="Go to https://shop.example/lamps and tick Alder Lamp")
        scope._page_url = "https://shop.example/lamps"
        scope._page_links = set()
        scope.note_click_options("https://shop.example/lamps", [], options)
        return scope.click_matches()

    assert len(matches(ControlOption("box", "", "Alder Lamp", 1), ControlOption("box", "", "Alder Lamp", 1))) == 1
    assert len(matches(ControlOption("box", "", "Alder Lamp", 1), ControlOption("box", "", "Alder Lamp", 2))) == 2
    assert len(matches(ClickOption("box", "", "Alder Lamp"), ClickOption("box", "", "Alder Lamp"))) == 2


def test_an_address_the_user_gave_is_not_rewritten_as_a_tick():
    url = "https://shop.example/help.tick"
    scope = BrowserHostScope(user_turn_text=f"Go to {url} and click Returns.")
    assert [c.name for c in scope.named_clicks] == ["returns"] and not scope.tick_requested
    assert BrowserHostScope(user_turn_text=f"Go to {url} and tick Alder Lamp.").tick_requested
    assert BrowserHostScope(user_turn_text=f"Go to {url}. Tick Alder Lamp.").tick_requested


@pytest.mark.parametrize("stop", ["!", "?", ".", ""])
def test_sentence_punctuation_after_an_address_ending_in_tick_keeps_the_tick(stop):
    scope = BrowserHostScope(user_turn_text=f"Go to https://shop.example/help.tick{stop} Tick Alder Lamp.")
    assert [c.name for c in scope.named_clicks] == ["alder lamp"] and scope.tick_requested
    assert scope.named_clicks[0].page == "https://shop.example/help.tick"


@pytest.mark.parametrize("quote", ["‘{}’", "'{}'", "“{}”", '"{}"'])
def test_a_quoted_name_keeps_its_tick_and_its_words(quote):
    ticked = BrowserHostScope(user_turn_text=f"Go to https://shop.example/lamps and tick {quote.format('Alder Lamp')}.")
    assert [c.name for c in ticked.named_clicks] == ["alder lamp"] and ticked.tick_requested
    named = BrowserHostScope(user_turn_text=f"Go to https://shop.example/lamps and click {quote.format('Rock and Tick Alder Lamp')}.")
    assert [c.name for c in named.named_clicks] == ["rock and tick alder lamp"] and not named.tick_requested
