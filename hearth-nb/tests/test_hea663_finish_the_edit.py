"""HEA-663: an exact edit the user named is made even when the model finishes without trying it."""

import errno

import pytest
from test_hea416_general_browser import READ, flags, opening, run_turn  # noqa: F401 - autouse fixture

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.browser.scope import BrowserHostScope
from hearth_nb_dev.eval.browser_fixture import (
    apply_browser_eval_fixture, browser_eval_prompt_base_url, clear_browser_eval_fixture,
)

CART = "https://shop.example/cart"
OTHER = "https://shop.example/lamp"
CLICK = ("browser_click", {"target": "#alder"})


def on_page(prompt, page=CART):
    scope = BrowserHostScope(user_turn_text=prompt)
    scope.note_page(page, ())
    return scope


@pytest.mark.parametrize("prompt, edit", [
    (f"Open {CART}. Then click #alder.", CLICK),
    (f"Open {OTHER} and {CART}. Then click #alder. Tell me the total.", CLICK),
    (f'Open {CART}, then fill #note with "blue ink".', ("browser_fill", {"target": "#note", "value": "blue ink"})),
])
def test_an_exact_edit_is_next_until_it_is_tried(prompt, edit):
    scope = on_page(prompt)
    assert scope.untried_edit() == edit
    scope.edits[scope.local_edit_key(CART, edit[0][8:], edit[1]["target"], edit[1].get("value"))] = False
    assert scope.untried_edit() is None


@pytest.mark.parametrize("prompt", [
    f"Open {CART}. If the Alder lamp is cheaper then click #alder.",
    f"Open {CART}. Then click #alder. Only do that when it is in stock.",
    f"Open {CART}. Choose the better lamp. Then click #alder.",
    f"Open {CART}. Then click #alder or tell me why not.",
    f"Open {CART} but don't click anything. Then click #alder.",
    f"Open {CART}. Then fill #name with saved detail display_name.",
    f"Open {CART}. Then click #alder. Open {OTHER}. Then click #alder.",
    f"Open {CART} and tell me the total.",
])
def test_other_requests_stay_with_the_model(prompt):
    assert on_page(prompt).untried_edit() is None


def test_only_on_the_page_the_user_named():
    prompt = f"Open {CART}. Then click #alder."
    assert on_page(prompt, OTHER).untried_edit() is None
    assert on_page(prompt, "").untried_edit() == ("browser_open", {"url": CART})
    assert on_page(f"Open {OTHER} and {CART}. Then click #alder.", "").untried_edit() is None
    assert on_page(f"Open {CART}. If it is in stock then click #alder.", "").untried_edit() is None


CONDITIONAL = f"Open {CART}. If the Alder lamp is under $10 then click #alder."


def test_a_conditional_edit_keeps_the_models_answer():
    scope = on_page(CONDITIONAL)
    for answer in ("It costs $24.50, so I have not selected it.", "It costs $24.50. Nothing was selected."):
        assert scope.unmade_edits_note(answer) == "I did not click #alder."
    assert scope.unmade_edits_note("It costs $24.50, so I did not click #alder.") == ""
    assert scope.unmade_edits_note("I did not click #alder-2.") == "I did not click #alder."
    scope.edits[scope.local_edit_key(CART, "click", "#alder", None)] = True
    assert scope.unmade_edits_note("It costs $9, so I selected it.") is None


@pytest.mark.parametrize("content", ["", "I selected it.", "I\u2019ve now clicked #alder.", "The Alder Lamp has been selected."])
def test_a_false_or_empty_answer_is_still_replaced(content):
    scope = on_page(CONDITIONAL)
    assert scope.unmade_edits_note(content) is None
    assert "did not complete" in scope.incomplete_reply()


def test_the_answer_is_replaced_for_exact_failed_or_unopened_edits():
    answer = "It costs $24.50."
    assert on_page(f"Open {CART}. Then click #alder.").unmade_edits_note(answer) is None
    assert on_page(CONDITIONAL, "").unmade_edits_note(answer) is None
    scope = on_page(CONDITIONAL)
    scope.edits[scope.local_edit_key(CART, "click", "#alder", None)] = False
    assert scope.unmade_edits_note(answer) is None


@pytest.mark.parametrize("name, value", [
    ("handoff", "Stopped."), ("failure", "Not verified."), ("edit_refused", True), ("signed_in_profile", True),
])
def test_never_after_a_stop_or_in_the_signed_in_profile(name, value):
    scope = on_page(f"Open {CART}. Then click #alder.")
    setattr(scope, name, value)
    assert scope.untried_edit() is None


def test_edits_keep_the_users_order():
    scope = on_page(f"Open {CART}. Then click #alder. Then click #birch.")
    assert scope.untried_edit() == CLICK
    scope.edits[scope.local_edit_key(CART, "click", "#birch", None)] = True
    assert scope.untried_edit() is None  # Going back could undo what the later edit did.


_PAGES = {
    "/lamp": "<h1>Alder Lamp</h1><p>Price: $24.50.</p>",
    "/cart": """<h1>Draft cart</h1><form id="cart" method="post" action="/complete">
        <label><input id="alder" name="lamp" value="a" type="checkbox">Alder Lamp ($24.50)</label>
        <label><input id="birch" name="lamp2" value="b" type="checkbox">Birch Lamp ($36.00)</label>
        <button id="finish" type="submit">Continue</button></form>""",
}


@pytest.fixture
def shop():
    pytest.importorskip("playwright")
    try:
        assert apply_browser_eval_fixture({"browser_eval_pages": _PAGES})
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

    reply, _, exchanges, _ = run_turn(
        monkeypatch, backend._TEST_BACKEND, steps, prompt=prompt,
        approval_gate=ApprovalGate(PendingApprovalStore()), chat_id="finish",
    )
    return reply, [message for message in exchanges[-1] if message["role"] == "tool"]


def test_chromium_makes_the_click_the_model_skipped(monkeypatch, shop):
    reply, tools = _turn(monkeypatch, f"Use your browser to open {shop}/lamp and {shop}/cart. Then click #alder.", [
        opening(shop + "/lamp"), opening(shop + "/cart"), "The cart is empty.", READ, "Alder Lamp is selected."])
    assert [message["name"] for message in tools] == ["browser_open", "browser_open", "browser_click", "browser_read"]
    assert "(use ID alder) checked" in tools[-1]["content"] and "(use ID birch) unchecked" in tools[-1]["content"]
    assert reply == "Alder Lamp is selected."


def test_chromium_never_clicks_twice(monkeypatch, shop):
    _, tools = _turn(monkeypatch, f"Use your browser to open {shop}/cart. Then click #alder.", [
        opening(shop + "/cart"), CLICK, "Alder Lamp is selected."])
    assert [message["name"] for message in tools] == ["browser_open", "browser_click"]


def test_chromium_steps_back_after_a_wrong_control(monkeypatch, shop):
    _, tools = _turn(monkeypatch, f"Use your browser to open {shop}/cart. Then click #alder.", [
        opening(shop + "/cart"), ("browser_click", {"target": "#birch"}), "Done."])
    assert [message["name"] for message in tools] == ["browser_open", "browser_click"]
    assert "exact control" in tools[-1]["content"]


def test_chromium_a_missing_control_is_tried_once(monkeypatch, shop):
    reply, tools = _turn(monkeypatch, f"Use your browser to open {shop}/cart. Then click #cedar.", [
        opening(shop + "/cart"), "Done.", "I clicked it."])
    assert [message["name"] for message in tools].count("browser_click") == 1
    assert "I clicked it" not in reply


def test_chromium_submit_still_goes_to_the_user(monkeypatch, shop):
    reply, _ = _turn(monkeypatch, f"Use your browser to open {shop}/cart. Then click #finish.", [
        opening(shop + "/cart"), "Your order was placed."])
    assert "Manual step" in reply and "order was placed" not in reply


def test_chromium_opens_the_one_named_page_the_model_skipped(monkeypatch, shop):
    reply, tools = _turn(monkeypatch, f"Use your browser to open {shop}/cart. Then click #finish.", [
        "Your order was placed.", "Your order was placed."])
    assert tools[0]["name"] == "browser_open"
    assert "Manual step" in reply and "order was placed" not in reply


def test_chromium_a_false_condition_gets_an_answer(monkeypatch, shop):
    reply, tools = _turn(
        monkeypatch, f"Use your browser to open {shop}/cart. If the Alder Lamp is under $10 then click #alder. Tell me the price.",
        [opening(shop + "/cart"), "The Alder Lamp costs $24.50, so I left it alone."])
    assert [message["name"] for message in tools] == ["browser_open"]
    assert reply == "The Alder Lamp costs $24.50, so I left it alone.\n\nI did not click #alder."
