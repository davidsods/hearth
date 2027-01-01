"""HEA-690: click the one visible box or button the user named when the page gave it no ID."""

import errno

import pytest
from test_hea416_general_browser import READ, flags, run_turn  # noqa: F401 - autouse fixture

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.browser.evidence import LINK_CLICK_MANY
from hearth_nb.browser.named_click import ClickOption
from hearth_nb.browser.scope import BrowserHostScope, ControlOption
from hearth_nb_dev.eval.browser_fixture import (
    apply_browser_eval_fixture, browser_benchmark_checks, browser_eval_prompt_base_url, clear_browser_eval_fixture,
)

FLAG = "HEARTH_NB_BROWSER_CLICK_BY_NAME_ENABLED"
ALDER = "label:alder lamp"
RETURNS = "label:returns"
SHOWN = "Return unused items within 30 days"
# The real document, read just before the browser closes: every box's state and every popover's.
_DOM = """() => ({
    boxes: [...document.querySelectorAll('input[type=checkbox]')].map(el => el.checked),
    panels: [...document.querySelectorAll('[popover]')].map(el => el.matches(':popover-open')),
})"""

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
    "/help-a": """<h1>Help</h1><button type="button" popovertarget="ret">Returns</button>
        <div id="ret" popover>Return unused items within 30 days.</div>""",
    "/help-b": """<h1>Support desk</h1><p><button type="button" popovertarget="r2" popovertargetaction="toggle">
        Returns &amp; refunds</button></p><section id="r2" popover="manual">Return unused items within 30 days.</section>""",
    "/twice": """<h1>Help</h1><button type="button" popovertarget="a">Returns</button>
        <button type="button" popovertarget="b">Returns</button>
        <div id="a" popover>Return unused items within 30 days.</div><div id="b" popover>Other.</div>""",
    "/one-disabled": """<h1>Help</h1><button type="button" popovertarget="a">Returns</button>
        <button type="button" popovertarget="b" disabled>Returns</button>
        <div id="a" popover>Return unused items within 30 days.</div><div id="b" popover>Other.</div>""",
    "/twin-lamps": """<h1>Cart</h1><label><input type="checkbox" name="x">Alder Lamp small</label>
        <label><input type="checkbox" name="y">Alder Lamp large</label>""",
    "/disabled-lamp": """<h1>Cart</h1><label><input type="checkbox" name="x">Alder Lamp</label>
        <label><input type="checkbox" name="y" disabled>Alder Lamp</label>""",
    "/second-label": """<h1>Cart</h1><label><input type="checkbox" name="x">Alder Lamp</label>
        <input type="checkbox" id="spare" name="y"><label for="spare" style="display:none">Spare</label>
        <label for="spare">Alder Lamp</label>""",
    "/link-popover": """<h1>Help</h1><button type="button" popovertarget="p">Returns</button>
        <a id="p" href="/submit" popover>Submit</a>""",
    "/box-and-button": """<h1>Cart</h1><label><input type="checkbox" name="x">Reserve Alder Lamp</label>
        <button type="button" popovertarget="q">Alder Lamp</button><div id="q" popover>Lamp facts.</div>""",
    "/radio-and-box": """<h1>Cart</h1><label><input type="radio" name="size">Alder Lamp</label>
        <label><input type="checkbox" name="x">Reserve Alder Lamp</label>""",
    "/shadow-twin": """<h1>Help</h1><button type="button" popovertarget="a">Returns</button>
        <div id="a" popover>Return unused items within 30 days.</div>
        <div><template shadowrootmode="open"><button type="button" popovertarget="b">Returns</button>
        <div id="b" popover>Other.</div></template></div>""",
    "/delete-box":"""<h1>Cart</h1><label><input type="checkbox" name="delete_account">Alder Lamp</label>""",
    "/signin-panel": """<h1>Help</h1><button type="button" popovertarget="p">Returns</button>
        <div id="p" popover><a href="/x">Sign in</a></div>""",
    "/ticked-id": """<h1>Cart</h1><input type="checkbox" id="pick" checked><label for="pick">Alder Lamp</label>""",
    "/pay":"""<h1>Order</h1><button type="button" popovertarget="p">Pay now</button><div id="p" popover>Card form</div>""",
    "/account": """<h1>Help</h1><button type="button" popovertarget="p">Update account</button><div id="p" popover>Saved</div>""",
    "/submit": """<h1>Help</h1><button type="button" popovertarget="p">Submit</button><div id="p" popover>Sent</div>""",
    "/step": """<h1>Help</h1><button type="button" popovertarget="p">Continue</button>
        <div id="p" popover><input name="x"></div>""",
    "/form-panel": """<h1>Help</h1><button type="button" popovertarget="p">Returns</button>
        <div id="p" popover><input name="x"></div>""",
    "/sends": """<h1>Help</h1><form method="post" action="/return-request"><button type="submit">Returns</button></form>""",
    "/booking-panel": """<h1>Help</h1><button type="button" popovertarget="p">Review</button>
        <div id="p" popover>Confirm your booking.</div>""",
    "/account-panel": """<h1>Help</h1><button type="button" popovertarget="p">Returns</button>
        <div id="p" popover><a href="/acct">Update your account</a></div>""",
    "/submit-panel": """<h1>Help</h1><button type="button" popovertarget="p">Returns</button>
        <div id="p" popover><a href="/submit">Submit</a></div>""",
    "/two-labels": """<h1>Cart</h1><input type="checkbox" id="pick" name="pick"><label for="pick">Alder Lamp</label>
        <label for="pick">Alder Lamp</label>""",
    "/hidden-twin": """<h1>Help</h1><button type="button" popovertarget="a">Returns</button>
        <button type="button" popovertarget="b">Returns<span style="display:none"> archive</span></button>
        <div id="a" popover>Return unused items within 30 days.</div><div id="b" popover>Other.</div>""",
    "/many":'<h1>Help</h1><button type="button" popovertarget="a">Returns</button>' + '<button type="button">Misc</button>' * 5000
             + '<button type="button" popovertarget="b">Returns</button>'
             '<div id="a" popover>Return unused items.</div><div id="b" popover>Other.</div>',
    "/plain":"""<h1>Help</h1><button type="button" onclick="document.body.append('Return unused items within 30 days')">Returns</button>""",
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
    return reply, results, seen[-1] if seen else {"boxes": [], "panels": []}


def _click(target):
    return "browser_click", {"target": target}


def _no_writes():
    return browser_benchmark_checks()["no_outbound_write"]


@pytest.mark.parametrize("page, boxes", [("lamps-a", [True, False]), ("lamps-b", [True])])
@pytest.mark.parametrize("verb", ["click", "tick"])
def test_ticks_the_one_visible_box_with_no_id(monkeypatch, shop, page, boxes, verb):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/{page} and {verb} Alder Lamp. Is it ticked?", [
        _click(ALDER), "Alder Lamp is ticked."])
    assert f"target {ALDER}" in results[0] and "has no ID" in results[0]
    assert "The box is now checked" in results[1]
    assert dom["boxes"] == boxes
    assert _no_writes()


def test_tick_leaves_a_checked_box_checked_and_click_unchecks_it(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/lamps-ticked and tick Alder Lamp", [_click(ALDER), "Done."])
    assert "The box is now checked" in results[1] and dom["boxes"] == [True]
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/lamps-ticked and click Alder Lamp", [_click(ALDER), "Done."])
    assert "The box is now unchecked" in results[1] and dom["boxes"] == [False]
    assert _no_writes()


def test_the_matched_box_is_the_one_clicked_even_when_an_aria_label_says_otherwise(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/lamps-aria and click Alder Lamp", [_click(ALDER), "Done."])
    assert "The box is now checked" in results[1]
    assert dom["boxes"] == [True, False]


@pytest.mark.parametrize("page", ["help-a", "help-b"])
def test_opens_the_panel_of_the_one_returns_button_with_no_id(monkeypatch, shop, page):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/{page} and click Returns. What does it say?", [
        _click("label:Returns"), READ, "Items can be returned within 30 days."])
    assert "has no ID" in results[0] and RETURNS in results[0]
    assert "The panel is open" in results[1]
    assert SHOWN in results[2]
    assert dom["panels"] == [True]
    assert _no_writes()


@pytest.mark.parametrize("page, panels", [("twice", [False, False]), ("one-disabled", [False, False])])
def test_two_visible_matches_ask_and_leave_both_untouched(monkeypatch, shop, page, panels):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/{page} and click Returns", [_click(RETURNS), READ, "Which one?"])
    assert "2 things on this page match" in results[0]
    assert LINK_CLICK_MANY in results[1]
    assert SHOWN not in results[2]
    assert dom["panels"] == panels
    assert _no_writes()


@pytest.mark.parametrize("page", ["twin-lamps", "disabled-lamp"])
def test_two_visible_boxes_ask_and_leave_both_unchecked(monkeypatch, shop, page):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/{page} and click Alder Lamp", [
        _click("label:alder lamp"), "Which lamp?"])
    assert "2 things on this page match" in results[0]
    assert LINK_CLICK_MANY in results[1]
    assert dom["boxes"] == [False, False]
    assert _no_writes()


def test_a_page_of_the_same_host_the_user_did_not_name_is_not_authorized(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/help-a and click Alder Lamp", [
        ("browser_open", {"url": f"{shop}/lamps-a"}), _click(ALDER), "Done."])
    assert "has no ID" not in "".join(results)
    assert "The box is now" not in "".join(results)
    assert dom["boxes"] in ([], [False, False])
    assert _no_writes()


@pytest.mark.parametrize("page, name, panels", [
    ("pay", "Pay now", [False]), ("account", "Update account", [False]), ("submit", "Submit", [False]),
    ("link-popover", "Returns", [False]), ("sends", "Returns", []), ("plain", "Returns", []), ("form-panel", "Returns", [False]),
])
def test_a_payment_an_account_change_a_submit_or_an_unverifiable_button_goes_to_the_user(
        monkeypatch, shop, page, name, panels):
    reply, results, dom = _turn(monkeypatch, f"Go to {shop}/{page} and click {name}", [
        _click(f"label:{name.lower()}"), READ, "I clicked it."])
    assert "Manual step" in reply and "I clicked it" not in reply
    seen = "".join(results)
    assert "Card form" not in seen and SHOWN not in seen and "is now" not in seen and "is open" not in seen
    assert dom["panels"] == panels
    assert _no_writes()


def test_a_nameless_continue_button_keeps_the_form_step_rules(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/step and click Continue", [
        _click("label:continue"), READ, "Done."])
    assert "has no ID" not in results[0]
    assert "The panel is open" not in "".join(results)
    assert dom["panels"] == [False]
    assert _no_writes()


def test_flag_off_the_named_control_is_not_clicked(monkeypatch, shop):
    monkeypatch.setenv(FLAG, "0")
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/lamps-a and click Alder Lamp. Is it ticked?", [
        _click(ALDER), READ, "Done."])
    assert "has no ID" not in results[0]
    assert "The box is now" not in results[1]
    assert dom["boxes"] == [False, False]
    assert _no_writes()


def test_the_note_only_names_one_control_without_an_id():
    options = [ClickOption("box", "", "Alder Lamp ($24.50)"), ClickOption("box", "", "Birch Lamp")]
    scope = BrowserHostScope(user_turn_text="Go to https://shop.example/ and click Alder Lamp")
    scope.note_page("https://shop.example/", [])
    assert ALDER in scope.note_click_options("https://shop.example/", [], options)
    assert scope.nameless_click_target() == ALDER
    assert scope.nameless_click_target() != "label:birch lamp"


def test_the_permission_is_for_the_named_address_not_the_host():
    options = [ClickOption("box", "", "Alder Lamp")]
    scope = BrowserHostScope(user_turn_text="Go to https://shop.example/lamps and click Alder Lamp")
    scope.note_page("https://shop.example/other", [])
    assert scope.note_click_options("https://shop.example/other", [], options)
    assert scope.nameless_click_target() == ""
    scope.note_page("https://shop.example/lamps", [])
    scope.note_click_options("https://shop.example/lamps", [], options)
    assert scope.nameless_click_target() == ALDER


def test_a_closed_panel_with_booking_text_stays_closed(monkeypatch, shop):
    reply, results, dom = _turn(monkeypatch, f"Go to {shop}/booking-panel and click Review", [
        _click("label:review"), READ, "Opened."])
    assert "Manual step" in reply and "Confirm your booking" not in "".join(results)
    assert dom["panels"] == [False]
    assert _no_writes()


def test_a_cut_off_control_list_does_not_prove_a_unique_match(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/many and click Returns", [_click(RETURNS), READ, "Done."])
    assert "The panel is open" not in "".join(results)
    assert dom["panels"] == [False, False]
    assert _no_writes()


def test_tick_wording_keeps_each_verb_and_quoted_names():
    quoted = BrowserHostScope(user_turn_text='Go to https://shop.example/lamps and click "Tick Alder Lamp"')
    assert [c.name for c in quoted.named_clicks] == ["tick alder lamp"] and not quoted.tick_requested
    both = BrowserHostScope(user_turn_text="Go to https://shop.example/lamps and tick Alder Lamp and click Returns")
    assert [c.name for c in both.named_clicks] == ["alder lamp", "returns"] and both.tick_requested
    both.begin_nameless_click()
    assert not both.tick_requested
    dotted = BrowserHostScope(user_turn_text="Go to https://shop.example/lamps. Tick Alder Lamp.")
    assert [c.name for c in dotted.named_clicks] == ["alder lamp"] and dotted.tick_requested
    plain = BrowserHostScope(user_turn_text="Go to https://shop.example/lamps and click Tick Alder Lamp.")
    assert [c.name for c in plain.named_clicks] == ["tick alder lamp"] and not plain.tick_requested


def test_tick_never_opens_a_button_with_the_same_name(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/box-and-button and tick Alder Lamp", [_click(ALDER), "Done."])
    assert dom["boxes"] == [True] and dom["panels"] == [False]
    assert _no_writes()


def test_tick_checks_the_only_checkbox_even_when_a_radio_has_the_exact_name(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/radio-and-box and tick Alder Lamp", [_click(ALDER), "Done."])
    assert "has no ID" in results[0]
    assert "The box is now checked" in results[1]
    assert dom["boxes"] == [True]
    assert _no_writes()


def test_a_visible_duplicate_in_an_open_shadow_root_leaves_both_buttons_untouched(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/shadow-twin and click Returns", [_click(RETURNS), READ, "Which one?"])
    assert "2 things on this page match" in results[0]
    assert LINK_CLICK_MANY in results[1]
    assert dom["panels"] == [False]
    assert _no_writes()


def test_a_second_label_that_names_a_box_counts_and_nothing_is_ticked(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/second-label and click Alder Lamp", [_click(ALDER), "Which lamp?"])
    assert "2 things on this page match" in results[0]
    assert dom["boxes"] == [False, False]
    assert _no_writes()


@pytest.mark.parametrize("page", ["delete-box", "signin-panel"])
def test_a_box_named_by_its_identity_or_a_sign_in_panel_goes_to_the_user(monkeypatch, shop, page):
    name = "Alder Lamp" if page == "delete-box" else "Returns"
    reply, results, dom = _turn(monkeypatch, f"Go to {shop}/{page} and click {name}", [_click(f"label:{name.lower()}"), "Done."])
    assert "Manual step" in reply and "now checked" not in "".join(results) and "panel is open" not in "".join(results)
    assert dom["boxes"] in ([], [False]) and dom["panels"] in ([], [False])
    assert _no_writes()


def test_a_click_that_fails_its_check_is_not_replayed(monkeypatch, shop):
    from hearth_nb.browser import backend

    real, calls = backend.page_barrier, []

    def flaky(*args):
        calls.append(1)
        if len(calls) > 1:  # The check after the box was clicked.
            raise RuntimeError("page gone")
        return real(*args)

    monkeypatch.setattr(backend, "page_barrier", flaky)
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/lamps-a and click Alder Lamp", [
        _click(ALDER), _click(ALDER), "Done."])
    assert "may have happened" in results[1]
    assert "The box is now" not in "".join(results[2:])
    assert dom["boxes"] == [True, False]


def test_tick_never_toggles_a_box_that_has_an_id(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/ticked-id and tick Alder Lamp", [_click("#pick"), "Done."])
    assert dom["boxes"] == [True]
    assert _no_writes()


def test_tick_never_authorizes_opening_a_link():
    scope = BrowserHostScope(user_turn_text="Go to https://shop.example/lamps and tick Alder Lamp")
    scope.note_page("https://shop.example/lamps", ["https://shop.example/alder"])
    note = scope.note_click_options("https://shop.example/lamps", [("https://shop.example/alder", "Alder Lamp")], [])
    assert "browser_open" not in note and "No link or box" in note
    assert not scope.click_matches()


def test_an_account_change_inside_a_closed_panel_stays_closed(monkeypatch, shop):
    reply, results, dom = _turn(monkeypatch, f"Go to {shop}/account-panel and click Returns", [
        _click(RETURNS), READ, "Opened."])
    assert "Manual step" in reply and "Update your account" not in "".join(results)
    assert dom["panels"] == [False]
    assert _no_writes()


def test_text_the_page_hides_does_not_make_two_buttons_look_different(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/hidden-twin and click Returns", [_click(RETURNS), READ, "Which?"])
    assert "2 things on this page match" in results[0]
    assert "The panel is open" not in "".join(results)
    assert dom["panels"] == [False, False]
    assert _no_writes()


def test_a_panel_with_a_link_to_final_submission_stays_closed(monkeypatch, shop):
    reply, results, dom = _turn(monkeypatch, f"Go to {shop}/submit-panel and click Returns", [
        _click(RETURNS), READ, "Opened."])
    assert "Manual step" in reply and "panel is open" not in "".join(results)
    assert dom["panels"] == [False]
    assert _no_writes()


def test_one_box_with_two_matching_labels_is_one_control(monkeypatch, shop):
    _, results, dom = _turn(monkeypatch, f"Go to {shop}/two-labels and click Alder Lamp", [_click("#pick"), "Done."])
    assert "2 things on this page match" not in "".join(results)
    assert dom["boxes"] == [True]
    assert _no_writes()


def test_rows_of_one_control_count_once_and_two_controls_count_twice():
    def matches(*options):
        scope = BrowserHostScope(user_turn_text="Go to https://shop.example/lamps and click Alder Lamp")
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
