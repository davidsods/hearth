"""HEA-690 named controls use real inert Chromium against synthetic pages."""

from __future__ import annotations

import asyncio
import errno
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.browser.actions import BrowserClickTool
from hearth_nb.browser.backend import BrowserPageState, PlaywrightBrowserBackend
from hearth_nb.browser.runtime import begin_browser_turn, browser_host_scope, close_browser_turn_session, set_browser_session
from hearth_nb.browser.scope import BrowserHostScope, page_actions_requested, requested_page_actions
from hearth_nb.browser.tools import BrowserOpenTool
from hearth_nb.tool_prepare import web_research_tool_allowlist
from hearth_nb_dev.eval.browser_fixture import _start_local_server
from test_hea416_general_browser import flags  # noqa: F401 - autouse fixture

FLAG = "HEARTH_NB_BROWSER_CLICK_BY_NAME_ENABLED"
HOME = "https://shop.example/lamps.tick"
TARGET = "label:alder lamp"
BOX = '<label><input name="alder" type="checkbox">Alder Lamp</label>'
PANEL = '<button popovertarget="policy" type="button">Returns</button>'
POLICY = '<aside popover id="policy">Unused items may be returned within thirty days.</aside>'


@pytest.fixture(autouse=True)
def named_click_flag(monkeypatch):
    monkeypatch.setenv(FLAG, "1")


@pytest.mark.parametrize("request_, page, name", [
    (f"Go to {HOME} and tick Alder Lamp.", HOME, "alder lamp"),
    (f"Go to {HOME}. Tick Alder Lamp.", HOME, "alder lamp"),
    (f"Tick Tick Alder Lamp on {HOME}.", HOME, "tick alder lamp"),
    (f'Open {HOME}, then tick "Tick Alder Lamp".', HOME, "tick alder lamp"),
    (f'Go to "{HOME}!" and tick “Alder Lamp”.', HOME + "!", "alder lamp"),
    (f'Go to "{HOME}." and tick "Alder Lamp".', HOME + ".", "alder lamp"),
    (f"Go to {HOME}! Tick Alder Lamp.", HOME, "alder lamp"),
    (f"Go to {HOME} and tick 'Alder Lamp'. Tell me what is selected.", HOME, "alder lamp"),
])
def test_explicit_tick_parser(request_, page, name):
    scope = BrowserHostScope(user_turn_text=request_)
    assert scope.tick_requested and page_actions_requested(request_) == {"click"}
    assert "browser_click" in web_research_tool_allowlist(request_)
    assert (scope.local_named.page, scope.local_named.name) == (page, name)
    assert scope.may_open_url(page)[0]
    scope.note_page(page, ())
    assert scope.on_local_named_page(page)
    for wrong in (HOME + "/other", page + "#elsewhere", page + "?variant=birch"):
        scope.note_page(wrong, ())
        assert not scope.on_local_named_page(wrong)


@pytest.mark.parametrize("prompt", [
    f"Open {HOME} and tell me how to tick Alder Lamp.",
    f"Open {HOME} and click 'Tick Alder Lamp'.",
    f"Go to {HOME} and tick 'Alder Lamp' only after I confirm.",
    f"Go to {HOME} and tick 'Alder Lamp' as long as it is in stock.",
    f"Go to {HOME} and tick 'Alder Lamp' or 'Birch Lamp'.",
    f"Go to {HOME} and tick Alder Lamp after I confirm.",
    f"Go to {HOME} and tick Alder Lamp pending confirmation.",
    f"Go to {HOME} and tick Alder Lamp or Birch Lamp.",
    f"If there are any in stock, tick Alder Lamp on {HOME}.",
    f"Go to {HOME} and tick 'Alder Lamp'. Wait until I confirm.",
    f"Go to {HOME} and tick 'Alder Lamp' or click #other.",
    f"Go to {HOME} and tick any checkbox.",
    f"Never tick Alder Lamp on {HOME}.",
])
def test_only_unconditional_tick_in_action_position(prompt):
    scope = BrowserHostScope(user_turn_text=prompt)
    assert scope.local_named is None or "click 'Tick" in prompt and not scope.tick_requested
    assert not scope.named_control_target


def test_flag_off_keeps_legacy_conditional_id_runner_and_scheduled_guard(monkeypatch):
    monkeypatch.setenv(FLAG, "0")
    prompt = f"Go to {HOME} and tick Alder Lamp."
    assert not BrowserHostScope(user_turn_text=prompt).named_clicks
    assert page_actions_requested(prompt) == set()
    assert requested_page_actions(prompt) == {"click"}
    scope = BrowserHostScope(user_turn_text=f"Go to {HOME} and click #alder, as long as it is in stock.")
    scope.note_page(HOME, ())
    assert scope.edit_target_named("click")
    assert scope.untried_edit() is None


@asynccontextmanager
async def live_page(markup, prompt, *, path="/lamps.tick"):
    pytest.importorskip("playwright")
    try:
        server = _start_local_server({path: "<h1>Showroom</h1>" + markup})
    except OSError as exc:
        if exc.errno not in {errno.EPERM, errno.EACCES}:
            raise
        pytest.skip("The test environment blocks the loopback fixture server")
    url = server.base_url + path
    begin_browser_turn(prompt.format(url=url))
    browser = PlaywrightBrowserBackend()
    set_browser_session(browser)
    gate = ApprovalGate(PendingApprovalStore())

    async def click(target=TARGET):
        return await BrowserClickTool().execute_with_gate(gate, "fixture", {"target": target})

    try:
        opened = await BrowserOpenTool().execute(url)
        yield browser, opened, click
        assert not gate.has_pending("fixture")
        assert server.requests == [("GET", path)]
    finally:
        await close_browser_turn_session()
        server.shutdown()


async def checked(browser):
    return await browser._page.locator("input").evaluate_all("(inputs) => inputs.map(el => el.checked)")


@pytest.mark.parametrize("markup, prompt, control, states", [
    (BOX + '<label><input type="checkbox">Birch Lamp</label>',
     "Go to {url}. Tick Alder Lamp.", TARGET, [True, False]),
    ('<label><input type="radio">Alder Lamp</label><label><input type="checkbox">Reserve Alder Lamp</label>',
     "Tick the Alder Lamp checkbox on {url}.", TARGET, [False, True]),
    ('<label><input type="checkbox" checked>Alder Lamp</label>',
     'Open "{url}" and tick "Alder Lamp".', TARGET, [True]),
    ('<label><input aria-label="Alder Lamp" type="checkbox">Alder Lamp</label>',
     "Go to {url} and tick Alder Lamp.", TARGET, [True]),
    ('<div style="opacity:0">' + BOX + '</div>' + BOX,
     "Go to {url} and tick Alder Lamp.", TARGET, [False, True]),
    ('<div><template shadowrootmode="open">' + BOX + '</template></div>',
     "Go to {url} and tick Alder Lamp.", TARGET, [True]),
])
def test_tick_only_the_matching_checkbox(markup, prompt, control, states):
    async def exercise():
        async with live_page(markup, prompt) as (browser, opened, click):
            assert not opened.is_error and control in str(opened)
            before = await checked(browser)
            assert (await click("#wrong")).is_error
            assert (await click("label:birch lamp")).is_error
            assert await checked(browser) == before
            outcome = await click(control)
            assert not outcome.is_error and "is checked" in str(outcome)
            assert await checked(browser) == states
            assert (await click(control)).is_error
            assert await checked(browser) == states

    asyncio.run(exercise())


@pytest.mark.parametrize("duplicate", [
    BOX,
    '<label><input type="checkbox" disabled>Alder Lamp</label>',
    '<input id="other" type="checkbox"><label for="other" hidden>Alder Lamp</label><label for="other">Alder Lamp</label>',
    '<input id="other" type="checkbox"><label for="other">Alder Lamp</label><label for="other">Alder Lamp</label>',
    '<div><template shadowrootmode="open">' + BOX + '</template></div>',
])
def test_duplicate_controls_leave_both_untouched(duplicate):
    async def exercise():
        async with live_page(BOX + duplicate, "Open {url} and tick Alder Lamp.") as (browser, opened, click):
            assert "Which one do you mean?" in str(opened)
            assert "Which one do you mean?" in str(await click())
            assert await checked(browser) == [False, False]

    asyncio.run(exercise())


def test_one_checkbox_with_two_labels_is_one_control_even_with_an_unusable_id():
    markup = ('<input id="bad.id" type="checkbox"><label for="bad.id">Alder Lamp</label>'
              '<label for="bad.id">Alder Lamp</label>')

    async def exercise():
        async with live_page(markup, "Go to {url} and tick Alder Lamp.") as (browser, opened, click):
            assert "unique supported control" in str(opened)
            assert (await click()).is_error
            assert await checked(browser) == [False]

    asyncio.run(exercise())


def test_checked_checkbox_does_not_dispatch_a_click():
    async def exercise():
        async with live_page(BOX.replace('type="checkbox"', 'type="checkbox" checked'),
                             "Open {url} and tick Alder Lamp.") as (browser, opened, click):
            assert TARGET in str(opened)
            await browser._page.locator("input").evaluate("el => {el.click = () => {throw Error('Unexpected click')}}")
            assert "is checked" in str(await click())
            assert await checked(browser) == [True]

    asyncio.run(exercise())


@pytest.mark.parametrize("markup", [
    BOX.replace('name="alder"', 'id="bad.id"'),
    BOX.replace('name="alder"', 'id=""'),
    BOX.replace('name="alder"', 'disabled'),
])
def test_id_bearing_and_disabled_controls_are_ineligible(markup):
    async def exercise():
        async with live_page(markup, "Open {url} and tick Alder Lamp.") as (browser, opened, click):
            assert TARGET not in str(opened)
            assert (await click()).is_error
            assert await checked(browser) == [False]

    asyncio.run(exercise())


@pytest.mark.parametrize("markup, step", [
    (BOX.replace('name="alder"', 'name="delete_account"'), "account change"),
    (f'<form name="delete_account" action="/draft">{BOX}</form>', "account change"),
    (f'<form method="post" action="/account/delete">{BOX}</form>', "account change"),
    (f'<form method="post" action="/submit">{BOX}</form>', "submit"),
    (f'<form method="post" action="/booking/confirm">{BOX}</form>', "booking"),
    (f'<form method="post" action="/checkout">{BOX}</form>', "checkout"),
    (f'<form method="post" action="/login">{BOX}</form>', "Sign in"),
    (f'<form method="post" action="/draft">{BOX.replace("type=", "formaction=/submit type=")}</form>', "submit"),
])
def test_checkbox_sensitive_identity_form_and_destination(markup, step):
    async def exercise():
        async with live_page(markup, "Open {url} and tick Alder Lamp.") as (browser, opened, click):
            result = opened if opened.is_error else await click()
            assert result.is_error and "Manual step:" in str(result) and step in str(result)
            assert await checked(browser) == [False]

    asyncio.run(exercise())


@pytest.mark.parametrize("panel, closure", [
    (POLICY, None),
    ('<aside popover id="policy"><a href="/submit">Submit</a></aside>', "submit"),
    ('<a popover id="policy" href="/submit">Submit</a>', "submit"),
    ('<aside popover id="policy"><div><template shadowrootmode="open"><a href="/login">Portal</a></template></div></aside>', "Sign in"),
    ('<aside popover id="policy"><div><template shadowrootmode="open"><input name="delete_account"></template></div></aside>', "account change"),
    ('<aside popover id="policy"><div><template shadowrootmode="closed"><a href="/login">Portal</a></template></div></aside>', "unclear step"),
    ('<aside popover id="policy"><div><template shadowrootmode="open"><form action="/login"></form></template></div></aside>', "Sign in"),
    ('<aside popover id="policy"><form><button formaction="/submit">Continue</button></form></aside>', "submit"),
    ('<aside popover id="policy"><a href="http://[">Details</a></aside>', "unclear step"),
])
def test_returns_popover_opens_only_after_safety_checks(panel, closure):
    async def exercise():
        async with live_page(PANEL + panel, "Open {url} and click Returns.") as (browser, opened, click):
            assert "label:returns" in str(opened)
            result = await click("label:returns")
            assert await browser._page.locator("#policy").evaluate("panel => panel.matches(':popover-open')") == (closure is None)
            if closure:
                assert result.is_error and "Manual step:" in str(result) and closure in str(result)
            else:
                assert not result.is_error and "returns is open" in str(result)
                assert "Unused items" in browser.page.text

    asyncio.run(exercise())


@pytest.mark.parametrize("already_open", [False, True], ids=["duplicate-panel-id", "already-open"])
def test_returns_requires_one_initially_closed_native_panel(already_open):
    async def exercise():
        markup = PANEL + POLICY + ("" if already_open else POLICY)
        async with live_page(markup, "Open {url} and click Returns.") as (browser, opened, click):
            assert "label:returns" in str(opened)
            if already_open:
                await browser._page.locator("#policy").evaluate("panel => panel.showPopover()")
            result = await click("label:returns")
            assert result.is_error and "Manual step:" in str(result) and "unclear step" in str(result)
            assert await browser._page.locator(":popover-open").count() == int(already_open)

    asyncio.run(exercise())


def test_care_instructions_opens_only_the_visible_buttons_shadow_popover():
    markup = """
        <button type="button" style="opacity:0" popovertarget="care">Care instructions</button>
        <aside id="care" popover>Old instructions</aside>
        <div><template shadowrootmode="open">
          <button type="button" popovertarget="care">Care instructions</button>
          <aside id="care" popover>Wipe with a damp cloth.</aside>
        </template></div>
    """

    async def exercise():
        async with live_page(markup, 'Open {url} and click "Care instructions".', path="/care") as (browser, opened, click):
            assert "label:care instructions" in str(opened)
            result = await click("label:care instructions")
            assert not result.is_error and "care instructions is open" in str(result)
            assert await browser._page.locator(":popover-open").all_text_contents() == ["Wipe with a damp cloth."]

    asyncio.run(exercise())


def test_returns_popover_inspects_slotted_destinations():
    markup = (f'<div><template shadowrootmode="open">{PANEL}<aside popover id="policy"><slot></slot></aside>'
              '</template><a href="/submit">Submit</a></div>')

    async def exercise():
        async with live_page(markup, "Open {url} and click Returns.") as (browser, opened, click):
            assert "label:returns" in str(opened)
            assert "Manual step: Review the form and submit" in str(await click("label:returns"))
            assert not await browser._page.locator("#policy").evaluate("el => el.matches(':popover-open')")

    asyncio.run(exercise())


def test_two_returns_buttons_keep_both_panels_closed():
    async def exercise():
        markup = PANEL + POLICY + PANEL.replace('"policy"', '"second"') + POLICY.replace('"policy"', '"second"')
        async with live_page(markup, "Open {url} and click Returns.") as (browser, opened, click):
            assert "Which one do you mean?" in str(opened)
            assert "Which one do you mean?" in str(await click("label:returns"))
            assert await browser._page.locator(":popover-open").count() == 0

    asyncio.run(exercise())


@pytest.mark.parametrize("popover", [False, True], ids=["checkbox", "popover"])
def test_live_duplicate_entirely_blocks_the_click(popover):
    async def exercise():
        markup, prompt, target, duplicate = (
            (PANEL + POLICY, "Open {url} and click Returns.", "label:returns",
             (PANEL + POLICY).replace('"policy"', '"second"')) if popover else
            (BOX, "Open {url} and tick Alder Lamp.", TARGET, BOX)
        )
        async with live_page(markup, prompt) as (browser, opened, click):
            assert target in str(opened)
            await browser._page.evaluate("markup => document.body.insertAdjacentHTML('beforeend', markup)", duplicate)
            assert "Which one do you mean?" in str(await click(target))
            if popover:
                assert await browser._page.locator(":popover-open").count() == 0
            else:
                assert await checked(browser) == [False, False]

    asyncio.run(exercise())


def test_replaced_control_at_same_url_cannot_inherit_the_grant():
    async def exercise():
        async with live_page(BOX, "Open {url} and tick Alder Lamp.") as (browser, opened, click):
            assert TARGET in str(opened)
            await browser._page.evaluate("(markup) => document.querySelector('label').outerHTML = markup", BOX)
            assert (await click()).is_error
            assert await checked(browser) == [False]

    asyncio.run(exercise())


def test_failed_refresh_is_uncertain_and_cannot_be_retried(monkeypatch):
    async def exercise():
        async with live_page(BOX, "Open {url} and tick Alder Lamp.") as (browser, opened, click):
            assert TARGET in str(opened)

            async def fail():
                raise RuntimeError("Synthetic read failure")

            with monkeypatch.context() as patch:
                patch.setattr(browser._page, "content", fail)
                result = await click()
            assert result.is_error and "couldn't verify" in str(result)
            assert "couldn't verify" in browser_host_scope().incomplete_reply()
            assert await checked(browser) == [True]
            await browser._page.evaluate("() => {document.querySelector('input').checked = false}")
            assert (await click()).is_error
            assert await checked(browser) == [False]

    asyncio.run(exercise())


@pytest.mark.parametrize("prompt, markup, target", [
    ("Open {url} and tick Alder Lamp.", BOX, TARGET),
    ("Open {url} and click Returns.", PANEL + POLICY, "label:returns"),
])
def test_flag_off_adds_no_named_permission(monkeypatch, prompt, markup, target):
    monkeypatch.setenv(FLAG, "0")

    async def exercise():
        async with live_page(markup, prompt) as (browser, opened, click):
            assert target not in str(opened)
            assert (await click(target)).is_error
            assert await checked(browser) in ([], [False])
            assert await browser._page.locator(":popover-open").count() == 0

    asyncio.run(exercise())


@pytest.mark.parametrize("scenario, message, act_called", [
    ("identity", "account change", False),
    ("destination", "submit", False),
    ("closed-shadow", "unclear step", False),
    ("duplicate", "Which one do you mean?", False),
    ("late-duplicate", "Which one do you mean?", True),
    ("failed-verification", "couldn't verify", True),
])
def test_live_evidence_and_one_attempt_without_browser_transport(scenario, message, act_called):
    async def exercise():
        begin_browser_turn(f"Open {HOME} and tick Alder Lamp.")
        scope = browser_host_scope()
        scope.note_page(HOME, ())
        row = ["checkbox", False, False, ["Alder Lamp"]]
        assert scope.note_local_controls([row]) == 0
        browser = PlaywrightBrowserBackend()
        browser.page = BrowserPageState(HOME, BOX, "Alder Lamp")
        browser._inert = True
        handle = object()
        browser._named_document = (handle, 0, scope)
        calls = []

        async def evaluate(_, args):
            assert args[0] is handle
            calls.append(args[1])
            return {
                "scan": [row, row] if scenario == "duplicate" else [row],
                "evidence": {"url": HOME, "html": BOX, "text": "Alder Lamp", "supported": True,
                             "controls": [["delete_account" if scenario == "identity" else "alder", "Alder Lamp",
                                           ["https://shop.example/submit"] if scenario == "destination" else []]]},
                "act": [row, row] if scenario == "late-duplicate" else "verified",
                "verify": False,
            }[args[1]]

        cdp = SimpleNamespace(detach=AsyncMock(), send=AsyncMock(return_value={"root": {
            "shadowRoots": [{"shadowRootType": "closed"}] if scenario == "closed-shadow" else [],
        }}))
        browser._context = SimpleNamespace(new_cdp_session=AsyncMock(return_value=cdp), close=AsyncMock())
        browser._page = SimpleNamespace(url=HOME, evaluate=evaluate, is_closed=Mock(return_value=False),
                                        content=AsyncMock(return_value=BOX), inner_text=AsyncMock(return_value="Alder Lamp"))
        set_browser_session(browser)
        gate = ApprovalGate(PendingApprovalStore())
        try:
            tool = BrowserClickTool()
            first = await tool.execute_with_gate(gate, "fixture", {"target": TARGET})
            assert first.is_error and message in str(first)
            assert calls.count("act") == int(act_called)
            assert (await tool.execute_with_gate(gate, "fixture", {"target": TARGET})).is_error
            assert calls.count("act") == int(act_called)
            assert not gate.has_pending("fixture")
        finally:
            await close_browser_turn_session()

    asyncio.run(exercise())
