"""The real inert Chromium workflow, using only synthetic loopback pages."""

from __future__ import annotations

import asyncio
import errno

import pytest

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.browser.actions import BrowserClickTool, BrowserFillTool
from hearth_nb.browser.backend import PlaywrightBrowserBackend
from hearth_nb.browser.form_controls import UNKNOWN_OPTION
from hearth_nb.browser.runtime import begin_browser_turn, browser_host_scope, close_browser_turn_session, set_browser_session
from hearth_nb.browser.tools import BrowserOpenTool
from hearth_nb_dev.eval.browser_fixture import _start_local_server
from test_hea416_general_browser import READ, flags, opening, run_turn  # noqa: F401


FORM = """
<h1>Stay details</h1>
<form action="/finish" method="post">
  <select id="adults" aria-label="Adults">
    <option value="one">1 adult</option><option value="pair">2 adults</option>
  </select>
  <label for="arrival">Check-in</label><input id="arrival" type="date">
  <button type="button" popovertarget="extras" popovertargetaction="show">Next</button>
  <section id="extras" popover="manual">
    <label><input id="breakfast" type="checkbox">Breakfast</label>
    <label><input type="radio" name="room" id="queen" checked>Queen room</label>
    <label><input type="radio" name="room" id="king">King room</label>
    <button id="finish">Confirm</button>
  </section>
</form>
"""


class ObservedBrowser(PlaywrightBrowserBackend):
    observed = None

    async def close(self):
        try:
            if self.page:
                self.observed = await self._page.evaluate("""() => ({
                    adults: document.querySelector('#adults').value,
                    arrival: document.querySelector('#arrival').value,
                    breakfast: document.querySelector('#breakfast').checked,
                    queen: document.querySelector('#queen').checked,
                    king: document.querySelector('#king').checked,
                    advanced: document.querySelector('#extras').matches(':popover-open'),
                })""")
        finally:
            await super().close()


@pytest.fixture
def site(monkeypatch):
    pytest.importorskip("playwright")
    monkeypatch.setenv("HEARTH_NB_BROWSER_FORM_CONTROLS_ENABLED", "1")
    servers = []

    def start(page):
        try:
            server = _start_local_server({"/stay": page})
        except OSError as exc:
            if exc.errno not in {errno.EPERM, errno.EACCES}:
                raise
            pytest.skip("The test environment blocks the loopback fixture server")
        servers.append(server)
        return server, server.base_url + "/stay"

    try:
        yield start
    finally:
        for server in servers:
            server.shutdown()


def fill(label, value):
    return "browser_fill", {"target": f"label:{label}", "value": value}


def test_booking_turn_reads_page_state_and_hands_off_before_confirm(monkeypatch, site):
    server, url = site(FORM)
    browser = ObservedBrowser()
    gate = ApprovalGate(PendingApprovalStore())
    prompt = f"Fill this booking form at {url} for 2 adults, check-in March 3, 2027, King room with Breakfast."
    reply, _, exchanges, deliveries = run_turn(monkeypatch, browser, [
        opening(url), READ, fill("Adults", "2 adults"), fill("Check-in", "2027-03-03"),
        ("browser_click", {"target": "label:Next"}), READ, fill("Breakfast", "checked"), fill("King room", "checked"),
        ("browser_click", {"target": "#finish"}), "The booking is confirmed.",
    ], prompt=prompt, approval_gate=gate, chat_id="fixture")
    assert browser.observed == {
        "adults": "pair", "arrival": "2027-03-03", "breakfast": True, "queen": False, "king": True, "advanced": True,
    }
    assert server.requests == [("GET", "/stay")]
    assert not gate.has_pending("fixture")
    assert deliveries == [reply]
    assert "Manual step: Review the form and submit it on the website." in reply
    assert "Advanced to the next form step" in reply
    assert all(row in reply for row in ("Adults: 2 adults", "Check-in: 2027-03-03", "Breakfast: checked", "King room: checked"))
    assert "The booking is confirmed" not in reply
    inputs = exchanges[-1]
    assert any('Dropdown "Adults" (options: 1 adult, 2 adults)' in message.get("content", "") for message in inputs)
    assert any('checkbox "Breakfast"' in message.get("content", "") for message in inputs)


def test_two_radio_sibling_labels_leave_selection_unchanged(monkeypatch, site):
    server, url = site(FORM)
    browser = ObservedBrowser()
    reply, _, _, deliveries = run_turn(monkeypatch, browser, [
        opening(url), ("browser_click", {"target": "label:Next"}), fill("King room", "checked"), "I set the room.",
    ], prompt=f"Fill the booking form at {url} for Queen room, possibly King room.",
        approval_gate=ApprovalGate(PendingApprovalStore()), chat_id="fixture")
    assert browser.observed["advanced"] and browser.observed["queen"] and not browser.observed["king"]
    assert UNKNOWN_OPTION in reply
    assert deliveries == [reply]
    assert server.requests == [("GET", "/stay")]


@pytest.mark.parametrize(("options", "value", "error"), [
    ('<option value="pair">2 adults</option>', "3 adults", "Which option should I use?"),
    ('<option value="pair">2 adults</option><option value="two">2 adults</option>', "2 adults", "Which option should I use?"),
    ('<option value="pair" disabled>2 adults</option>', "2 adults", "Which option should I use?"),
    ('<option value="pair" hidden>2 adults</option>', "2 adults", "Which option should I use?"),
])
def test_bad_option_is_a_clarification_and_does_not_edit(options, value, error, site):
    server, url = site(f'<select aria-label="Adults"><option value="one">1 adult</option>{options}</select>')

    async def exercise():
        begin_browser_turn(f"Fill this form at {url} for {value}.")
        browser = PlaywrightBrowserBackend()
        set_browser_session(browser)
        try:
            assert not (await BrowserOpenTool().execute(url)).is_error
            gate = ApprovalGate(PendingApprovalStore())
            result = await BrowserFillTool().execute_with_gate(gate, "fixture", fill("Adults", value)[1])
            assert result.is_error and error in str(result)
            assert error in browser_host_scope().incomplete_reply()
            assert await browser._page.get_by_label("Adults").input_value() == "one"
            assert not gate.has_pending("fixture")
        finally:
            await close_browser_turn_session()

    asyncio.run(exercise())
    assert server.requests == [("GET", "/stay")]


def test_password_and_credentials_never_reach_fill(site):
    server, url = site('<form><label>Access <input type="password"></label></form>')

    async def exercise():
        begin_browser_turn(f"Fill this form at {url}.")
        browser = PlaywrightBrowserBackend()
        set_browser_session(browser)
        try:
            opened = await BrowserOpenTool().execute(url)
            assert opened.is_error and "Enter your password on the website." in str(opened)
            gate = ApprovalGate(PendingApprovalStore())
            result = await BrowserFillTool().execute_with_gate(gate, "fixture", fill("Access", "fixture-entry")[1])
            assert result.is_error and "Enter your password on the website." in str(result)
            assert await browser._page.locator('input[type="password"]').input_value() == ""
            assert not gate.has_pending("fixture")
        finally:
            await close_browser_turn_session()

    asyncio.run(exercise())
    assert server.requests == [("GET", "/stay")]


@pytest.mark.parametrize(("button", "message"), [
    ('<button id="next">Next</button>', "Review the form and submit it on the website."),
    ('<button type="button" id="next" onclick="this.dataset.clicked = 1">Next</button>', "Continue to the next step"),
    ('<button type="button" id="next" popovertarget="extras">Confirm</button>', "Review the form and submit"),
])
def test_unproven_next_and_terminal_buttons_are_never_clicked(button, message, site):
    server, url = site(f'<form action="/finish" method="post">{button}<section id="extras" popover></section></form>')

    async def exercise():
        begin_browser_turn(f"Fill this form at {url}.")
        browser = PlaywrightBrowserBackend()
        set_browser_session(browser)
        try:
            assert not (await BrowserOpenTool().execute(url)).is_error
            gate = ApprovalGate(PendingApprovalStore())
            result = await BrowserClickTool().execute_with_gate(gate, "fixture", {"target": "#next"})
            assert result.is_error and message in str(result)
            assert await browser._page.locator("#next").get_attribute("data-clicked") is None
            assert not await browser._page.locator("#extras").is_visible()
            assert not gate.has_pending("fixture")
        finally:
            await close_browser_turn_session()

    asyncio.run(exercise())
    assert server.requests == [("GET", "/stay")]
