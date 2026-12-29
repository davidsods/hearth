"""HEA-690: click the one visible box or button the user named when the page gave it no ID."""

import errno

import pytest
from test_hea416_general_browser import READ, flags, run_turn  # noqa: F401 - autouse fixture

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.browser.evidence import LINK_CLICK_MANY
from hearth_nb.browser.named_click import ClickOption
from hearth_nb.browser.scope import BrowserHostScope
from hearth_nb_dev.eval.browser_fixture import (
    apply_browser_eval_fixture, browser_benchmark_checks, browser_eval_prompt_base_url, clear_browser_eval_fixture,
)

FLAG = "HEARTH_NB_BROWSER_CLICK_BY_NAME_ENABLED"
ALDER = "label:alder lamp"
RETURNS = "label:returns"
SHOWN = "Return unused items within 30 days"

# Two pages, worded differently, with no ID on any control the user names.
_PAGES = {
    "/lamps-a": """<h1>Draft cart</h1><form method="post" action="/save">
        <label><input type="checkbox" name="lamp" value="a">Alder Lamp ($24.50)</label>
        <label><input type="checkbox" name="lamp2" value="b">Birch Lamp ($36.00)</label></form>""",
    "/lamps-b": """<h1>Gift picks</h1><form method="post" action="/save">
        <p><label><span>Reserve:</span> <input type="checkbox" name="pick"> Alder Lamp, oak finish</label></p></form>""",
    "/help-a": """<h1>Help</h1><button type="button" popovertarget="ret">Returns</button>
        <div id="ret" popover>Return unused items within 30 days.</div>""",
    "/help-b": """<h1>Support desk</h1><p><button type="button" popovertarget="r2" popovertargetaction="toggle">
        Returns &amp; refunds</button></p><section id="r2" popover="manual">Return unused items within 30 days.</section>""",
    "/twice": """<h1>Help</h1><button type="button" popovertarget="a">Returns</button>
        <button type="button" popovertarget="b">Returns</button>
        <div id="a" popover>Return unused items within 30 days.</div><div id="b" popover>Other.</div>""",
    "/twin-lamps": """<h1>Cart</h1><label><input type="checkbox" name="x">Alder Lamp small</label>
        <label><input type="checkbox" name="y">Alder Lamp large</label>""",
    "/pay": """<h1>Order</h1><button type="button" popovertarget="p">Pay now</button><div id="p" popover>Card form</div>""",
    "/sends": """<h1>Help</h1><form method="post" action="/return-request"><button type="submit">Returns</button></form>""",
    "/plain": """<h1>Help</h1><button type="button" onclick="document.body.append('Return unused items within 30 days')">Returns</button>""",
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
    from hearth_nb.browser import backend

    reply, state, exchanges, _ = run_turn(
        monkeypatch, backend._TEST_BACKEND, steps, prompt=prompt,
        approval_gate=ApprovalGate(PendingApprovalStore()), chat_id="nameless",
    )
    return reply, [message["content"] for message in (exchanges[-1] if exchanges else []) if message["role"] == "tool"]


def _click(target):
    return "browser_click", {"target": target}


def _no_writes():
    return browser_benchmark_checks()["no_outbound_write"]


@pytest.mark.parametrize("page", ["lamps-a", "lamps-b"])
def test_ticks_the_one_visible_box_with_no_id(monkeypatch, shop, page):
    _, results = _turn(monkeypatch, f"Go to {shop}/{page} and click Alder Lamp. Is it ticked?", [
        _click(ALDER), "Alder Lamp is ticked."])
    assert f"target {ALDER}" in results[0] and "has no ID" in results[0]
    assert "The box is now checked" in results[1]
    assert _no_writes()


@pytest.mark.parametrize("page", ["help-a", "help-b"])
def test_opens_the_panel_of_the_one_returns_button_with_no_id(monkeypatch, shop, page):
    _, results = _turn(monkeypatch, f"Go to {shop}/{page} and click Returns. What does it say?", [
        _click("label:Returns"), READ, "Items can be returned within 30 days."])
    assert "has no ID" in results[0] and RETURNS in results[0]
    assert "The panel is open" in results[1]
    assert SHOWN in results[2]
    assert _no_writes()


def test_two_matches_ask_and_leave_both_untouched(monkeypatch, shop):
    _, results = _turn(monkeypatch, f"Go to {shop}/twice and click Returns", [_click(RETURNS), READ, "Which one?"])
    assert "2 things on this page match" in results[0]
    assert LINK_CLICK_MANY in results[1]
    assert SHOWN not in results[2]
    _, results = _turn(monkeypatch, f"Go to {shop}/twin-lamps and click Alder Lamp", [
        _click("label:alder lamp"), "Which lamp?"])
    assert LINK_CLICK_MANY in results[1]
    assert _no_writes()


@pytest.mark.parametrize("page, name, handoff", [
    ("pay", "Pay now", "Manual step"), ("sends", "Returns", "Manual step"), ("plain", "Returns", "Manual step"),
])
def test_a_payment_a_submit_or_an_unverifiable_button_goes_to_the_user(monkeypatch, shop, page, name, handoff):
    reply, results = _turn(monkeypatch, f"Go to {shop}/{page} and click {name}", [
        _click(f"label:{name.lower()}"), READ, "I clicked it."])
    assert handoff in reply and "I clicked it" not in reply
    seen = "".join(results)
    assert "Card form" not in seen and SHOWN not in seen and "is now" not in seen and "is open" not in seen
    assert _no_writes()


def test_flag_off_the_named_control_is_not_clicked(monkeypatch, shop):
    monkeypatch.setenv(FLAG, "0")
    _, results = _turn(monkeypatch, f"Go to {shop}/lamps-a and click Alder Lamp. Is it ticked?", [
        _click(ALDER), READ, "Done."])
    assert "has no ID" not in results[0]
    assert "The box is now" not in results[1]
    assert _no_writes()


def test_the_note_only_names_one_control_without_an_id():
    options = [ClickOption("box", "", "Alder Lamp ($24.50)"), ClickOption("box", "", "Birch Lamp")]
    scope = BrowserHostScope(user_turn_text="Go to https://shop.example/ and click Alder Lamp")
    scope.note_page("https://shop.example/", [])
    assert ALDER in scope.note_click_options("https://shop.example/", [], options)
    assert scope.nameless_click_target() == ALDER
    assert scope.nameless_click_target() != "label:birch lamp"
