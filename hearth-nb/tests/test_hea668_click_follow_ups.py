"""HEA-668: "now click Returns" continues on the page the user last asked for in that chat."""

import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_hea416_general_browser import READ, flags, opening, run_turn  # noqa: F401 - autouse fixture
from test_hea658_click_by_name import FLAG, HOME, HOURS, RETURNS, click_by_name, on_page, shop  # noqa: F401

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.browser import follow_up
from hearth_nb.browser.runtime import _BROWSER_SCOPE
from hearth_nb.browser.scope import BrowserHostScope

DATA = Path("/synthetic")


@pytest.fixture(autouse=True)
def empty():
    follow_up._LAST.clear()
    yield
    follow_up._LAST.clear()


def ended(scope, *, chat="a", user="u", **ctx):
    token = _BROWSER_SCOPE.set(scope)
    try:
        follow_up.remember_page(SimpleNamespace(
            settings=SimpleNamespace(data_dir=DATA), trace_channel="telegram", chat_id=chat, user_id=user,
            **{"file_context": None} | ctx))
    finally:
        _BROWSER_SCOPE.reset(token)


def then(text, *, chat="a", user="u", typed=True):
    return follow_up.full_request(text, data_dir=DATA, channel="telegram", chat_id=chat, user_id=user, typed=typed)


def opened(prompt=f"Open {HOME}. What is it?"):
    scope = BrowserHostScope(user_turn_text=prompt)
    scope.note_page(HOME, ())
    return scope


@pytest.mark.parametrize("text, command", [
    ("now click Returns", "click Returns"),
    ("Click Returns.", "click Returns."),
    ("OK, can you click the Returns link and tell me the deadline?", "click the Returns link and tell me the deadline?"),
    ("Then click “Opening hours”", 'click "Opening hours"'),
])
def test_a_follow_up_becomes_the_full_request(text, command):
    ended(opened())
    assert then(text) == (f"Open {HOME} and {command}", "")


@pytest.mark.parametrize("text", [
    "click it", "click the first link", "click #returns", "What happens if I click Returns?", "Returns", "thanks",
    "don't click Returns", "click Returns but don't open anything", "click Returns on https://other.example/",
    "now click Returns\nand Support", "click through rates are falling",
])
def test_other_messages_are_left_alone_and_end_it(text):
    ended(opened())
    assert then(text) == ("", "")
    assert then("now click Returns") == ("", "")


@pytest.mark.parametrize("other", [{"chat": "b"}, {"user": "v"}, {"typed": False}])
def test_only_the_same_person_typing_in_the_same_chat(other):
    ended(opened())
    assert then("now click Returns", **other) == ("", "")


def test_it_expires_and_needs_the_flag(monkeypatch):
    ended(opened())
    now = time.monotonic()
    monkeypatch.setattr(follow_up.time, "monotonic", lambda: now + follow_up.KEEP_SECONDS + 5)
    assert then("now click Returns") == ("", "")
    monkeypatch.undo()
    monkeypatch.setenv("HEARTH_NB_BROWSER_CLICK_BY_NAME_ENABLED", "0")
    ended(opened())
    assert not follow_up._LAST


@pytest.mark.parametrize("name, value", [
    ("handoff", "Stopped."), ("failure", "Not verified."), ("signed_in_profile", True), ("unresolved_open_failures", {HOME: HOME}),
])
def test_nothing_is_kept_after_a_stop(name, value):
    scope = opened()
    setattr(scope, name, value)
    ended(scope)
    assert not follow_up._LAST


def test_nothing_is_kept_with_a_file():
    ended(opened(), file_context="text")
    assert not follow_up._LAST


def test_a_link_the_user_named_is_where_it_continues():
    def click(url):
        scope = on_page(f"Open {HOME} and click Returns", (url, "Returns"))
        assert scope.may_open_url(url)[0] and scope.note_open(url) is None
        scope.finish_open(success=True)
        scope.note_page(url, ())
        ended(scope)

    click(RETURNS)
    assert then("now click Refunds")[0] == f"Open {RETURNS} and click Refunds"
    click(RETURNS + "?order=synthetic")  # Chat history would keep this address.
    assert then("now click Refunds") == ("", "")


def test_a_page_the_user_did_not_choose_is_not_used():
    scope = opened(f"Open {HOME} and {HOURS}")
    scope.note_page("https://shop.example/elsewhere", ())
    ended(scope)
    assert not follow_up._LAST


def asked():
    scope = on_page(f"Open {HOME} and click Order", (HOURS, "Order status"), (RETURNS, "Order history"))
    scope.finish_open(success=False, preserve_page=True)  # The model tried one of them and was refused.
    ended(scope)


@pytest.mark.parametrize("answer, command", [
    ("Order status", 'click "order status"'), ("the order history one", 'click "order history"'),
    ("Status.", "click status"), ("click Order status", "click Order status"),
])
def test_an_answer_to_which_one(answer, command):
    asked()
    assert then(answer) == (f"Open {HOME} and {command}", "")


@pytest.mark.parametrize("answer", ["Order", "Returns", "neither", "What is my order status?", "ok"])
def test_an_unclear_answer_is_not_a_click(answer):
    asked()
    assert then(answer) == ("", "")


def test_changes_on_the_closed_page_are_not_assumed():
    scope = opened()
    scope.edits[HOME, "click", "#alder", None] = True
    ended(scope)
    assert then("now click Birch Lamp") == ("", follow_up.CHANGES_LOST)


def _turn(monkeypatch, prompt, steps):
    from hearth_nb.browser import backend

    reply, state, exchanges, _ = run_turn(
        monkeypatch, backend._TEST_BACKEND, steps, prompt=prompt,
        approval_gate=ApprovalGate(PendingApprovalStore()), chat_id="follow",
    )
    return reply, [obs.requested_url for obs in state.page_observations if obs.tool == "browser_open"]


def test_chromium_continues_and_answers_which_one(monkeypatch, shop):  # noqa: F811
    _turn(monkeypatch, f"Use your browser to open {shop}/. What is it?", [opening(shop + "/"), "A shop."])
    reply, urls = _turn(monkeypatch, "now click Order", ["Order status or Order history?"])
    assert urls == [shop + "/"]
    reply, urls = _turn(monkeypatch, "Order status", [opening(shop + "/orders/status"), "It shipped."])
    assert urls == [shop + "/", shop + "/orders/status"] and reply == "It shipped."


def test_chromium_checkout_still_goes_to_the_user(monkeypatch, shop):  # noqa: F811
    _turn(monkeypatch, f"Use your browser to open {shop}/. What is it?", [opening(shop + "/"), "A shop."])
    reply, _ = _turn(monkeypatch, "now click Checkout", [opening(shop + "/checkout"), "I opened the checkout."])
    assert "Manual step" in reply and "I opened the checkout" not in reply
