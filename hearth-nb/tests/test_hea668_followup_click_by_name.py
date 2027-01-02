"""Browser follow-ups through chat with a synthetic shop and a model at its SDK edge."""

import asyncio
import json

import httpx
import pytest
from test_hea416_general_browser import flags  # noqa: F401 - shared browser environment fixture

from hearth_nb.app import chat
from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.browser.backend import FakeBrowserBackend, set_browser_backend_for_tests
from hearth_nb.integrity_hook import TurnIntegrityState
from hearth_nb.turn_policy import TurnRoute
from hearth_nb.web_search_runtime import page_fetch_failed_tool_message
from hearth_nb_dev.eval.browser_fixture import (
    apply_browser_eval_fixture,
    browser_benchmark_checks,
    clear_browser_eval_fixture,
)

FLAG = "HEARTH_NB_BROWSER_CLICK_BY_NAME_ENABLED"
SITE = "https://shop.example"
PAGES = {
    "/": '<h1>Shop</h1><a href="/old-returns">Returns</a>',
    "/help": """<h1>Help</h1><a href="/returns">Returns</a>
        <a href="/orders/status">Order status</a><a href="/orders/history">Order history</a>
        <a href="/checkout">Checkout</a><a href="/login">Sign in</a>
        <a href="/option/declined">Response Cancel</a><a href="/option/later">Response Later</a>""",
    "/option/declined": "<p>Response choices for the order survey.</p>",
    "/returns": "<p>Return unused lamps within 45 days.</p>",
    "/orders/status": "<p>Your lamp has shipped.</p>",
    "/orders/history": "<p>You ordered two lamps.</p>",
    "/draft": """<h1>Draft</h1><form method="post" action="/done">
        <label><input id="wrap" name="wrap" type="checkbox">Gift wrap</label>
        <label><input id="receipt" name="receipt" type="checkbox" checked>Gift receipt</label>
        <button id="done" type="submit">Submit order</button></form>""",
}


class ShopBrowser(FakeBrowserBackend):
    """Serve HTML or a missing page at the browser boundary for link-only trips."""

    def __init__(self, pages):
        super().__init__(fixtures={SITE + path: html for path, html in sorted(
            pages.items(), key=lambda item: len(item[0]), reverse=True,
        )})
        self.addresses = {SITE + path for path in pages}
        self.requested = set()

    async def open_url(self, url, *, tool, scope):
        self.requested.add(url)
        if url not in self.addresses:
            return page_fetch_failed_tool_message(url)
        return await super().open_url(url, tool=tool, scope=scope)


@pytest.fixture
def browser(monkeypatch):
    async def ollama(_client, request, **_kwargs):
        assert request.url.host == "127.0.0.1"
        assert request.url.path == "/v1/chat/completions"
        chunks = [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "I looked at the page."}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        return httpx.Response(200, request=request, headers={"Content-Type": "text/event-stream"},
                              text="".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n")

    monkeypatch.setattr(httpx.AsyncClient, "send", ollama)
    # Nanobot's optional vocabulary download is unrelated to the synthetic chat.
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv("HEARTH_TRACING", "0")
    gate = ApprovalGate(PendingApprovalStore())

    def setup(gets, *, pages=PAGES, chromium=False, **benchmark):
        clear_browser_eval_fixture()
        if chromium:
            pytest.importorskip("playwright", reason="The native checkbox and submit checks require Chromium.")
            assert apply_browser_eval_fixture({
                "browser_eval_pages": pages,
                "browser_benchmark": {"synthetic_origin": SITE, "gets": gets, **benchmark},
            })
        else:
            backend = ShopBrowser(pages)
            set_browser_backend_for_tests(backend)

        def turn(prompt, *, sender="owner", chat_id="shop", **kwargs):
            # A plain model reply leaves the real runner responsible for finishing the named action.
            state = TurnIntegrityState(user_text=prompt)
            reply = asyncio.run(chat(prompt, user_id=sender, chat_id=chat_id,
                                     approval_gate=gate, integrity_state=state, **kwargs))
            opened = [obs.final_url for obs in state.page_observations
                      if obs.tool == "browser_open" and obs.final_url]
            return reply, opened

        def check_browser():
            if chromium:
                assert all(browser_benchmark_checks().values())
            else:
                assert backend.requested == {SITE + path for path in gets}

        return turn, gate, check_browser

    try:
        yield setup
    finally:
        clear_browser_eval_fixture()


@pytest.mark.parametrize("command", ["Now click Returns", "tap Returns"])
def test_followup_uses_latest_successful_open_for_same_sender_and_chat(browser, monkeypatch, command):
    turn, _, check = browser(["/", "/help", "/missing", "/returns"])
    assert turn(f"Open {SITE}/ and click Missing")[1] == [SITE + "/"]
    assert turn(f"Open {SITE}/help and click Missing")[1] == [SITE + "/help"]
    assert not turn(f"Open {SITE}/missing and click Missing")[1]
    assert not turn(command, sender="guest")[1]
    assert not turn(command, chat_id="another-shop")[1]
    assert not turn(command, model_user_text=command)[1]
    monkeypatch.setenv(FLAG, "0")
    assert not turn(command)[1]
    monkeypatch.setenv(FLAG, "1")
    assert turn(command)[1] == [SITE + "/help", SITE + "/returns"]
    check()


def test_followup_asks_again_then_opens_the_requested_choice(browser):
    turn, _, check = browser(["/help", "/orders/history"])
    reply, opened = turn(f"Open {SITE}/help and click Order")
    assert "Which one" in reply and "Order status" in reply and "Order history" in reply
    assert opened == [SITE + "/help"]
    reply, opened = turn("Order")
    assert "Which one" in reply and opened == [SITE + "/help"]
    assert turn("Order history")[1] == [SITE + "/help", SITE + "/orders/history"]
    check()


@pytest.mark.parametrize("supply_route", [False, True])
def test_followup_preserves_offered_choices_when_a_turn_does_not_bind(browser, supply_route):
    turn, _, check = browser(["/help", "/orders/history"])
    reply, opened = turn(f"Open {SITE}/help and click Order")
    assert "Which one" in reply and "Order history" in reply and opened == [SITE + "/help"]
    if supply_route:
        assert not turn("Order history", turn_route=TurnRoute(tool_profile="none"))[1]
    else:
        assert not turn("Order histroy")[1]
    assert turn("Order history")[1] == [SITE + "/help", SITE + "/orders/history"]
    check()


def test_followup_does_not_open_a_replacement_for_an_offered_choice(browser):
    turn, _, _ = browser(["/help"])
    reply, opened = turn(f"Open {SITE}/help and click Order")
    assert "Which one" in reply and "Order history" in reply and opened == [SITE + "/help"]
    changed = {**PAGES, "/help": PAGES["/help"].replace("/orders/history", "/orders/replacement")}
    turn, _, check = browser(["/help"], pages=changed)
    reply, opened = turn("Order history")
    assert "current page" in reply and "Nothing was clicked" in reply
    assert opened == [SITE + "/help"]
    check()


def test_followup_tick_checks_the_named_box_without_submitting(browser):
    turn, _, check = browser(["/draft"], chromium=True, draft_path="/draft", controls={"wrap": True, "receipt": True})
    assert turn(f"Open {SITE}/draft and click Missing")[1] == [SITE + "/draft"]
    reply, opened = turn("tick Gift wrap")
    assert opened == [SITE + "/draft"]
    assert "checked" in reply.lower()
    check()


@pytest.mark.parametrize("choice", ["Checkout", "Sign in", "Submit order"])
def test_followup_leaves_sensitive_steps_with_the_user(browser, choice):
    path = "/draft" if choice == "Submit order" else "/help"
    turn, _, check = browser([path], chromium=path == "/draft")
    assert turn(f"Open {SITE}{path} and click Missing")[1] == [SITE + path]
    reply, opened = turn(f"tap {choice}")
    assert "Manual step" in reply
    assert opened == [SITE + path]
    check()


def test_approval_reply_takes_precedence_over_bare_choice(browser):
    turn, gate, check = browser(["/help", "/option/declined"])
    reply, opened = turn(f"Open {SITE}/help and click Response")
    assert "Which one" in reply and "Response Cancel" in reply and opened == [SITE + "/help"]
    gate.request("shop", action_type="synthetic_action", impact=ImpactTag.BEHAVIOR,
                 summary="Change the synthetic draft", user_id="owner")
    assert gate.has_pending("shop")
    reply, opened = turn("cancel")
    assert not opened and not gate.has_pending("shop")
    assert "cancel" in reply.lower()
    assert turn("cancel")[1] == [SITE + "/help", SITE + "/option/declined"]
    check()
