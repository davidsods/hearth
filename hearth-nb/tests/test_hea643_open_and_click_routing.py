"""HEA-643: "Open https://… and click X" gets the tools that can click."""

import pytest
from test_hea416_general_browser import flags  # noqa: F401 - autouse fixture

from hearth_nb.browser.evidence import LINK_CLICK_UNSURE, LINK_NOT_REQUESTED, PageObservation
from hearth_nb.browser.scope import BrowserHostScope
from hearth_nb.browser.tools import BrowserOpenTool
from hearth_nb.intent_router import route_from_intent
from hearth_nb.prompts.loader import format_browser_read_tools_block
from hearth_nb.tool_prepare import BROWSER_READ_INTENT_TOOLS, WEB_FETCH_ONLY_TOOLS, web_research_tool_allowlist
from hearth_nb.web_turn_reply import page_failure_reply

_URL = "https://shop.example/cart"


@pytest.mark.parametrize("request_, kinds", [
    ("Open https://www.irs.gov/payments and click Pay now", {"click"}),
    (f"Open {_URL}. Then click #alder. Tell me what is selected.", {"click"}),
    (f"Please go to {_URL}, tell me the total, and then click #alder", {"click"}),
    (f"Can you open {_URL} and click the first box?", {"click"}),
    (f"On {_URL}, click #alder", {"click"}),
    (f"Click #alder on {_URL}", {"click"}),
    (f"Open {_URL}, now please click #alder", {"click"}),
    (f'Visit {_URL} and fill #name with "Sam", then click #gift', {"fill", "click"}),
    (f"Open {_URL} and submit the form", {"submit"}),
    (f"Open {_URL} and click #alder but don't submit anything", {"click"}),
    ("Open http://127.0.0.1:8080/cart and click #alder", {"click"}),
])
def test_a_command_to_act_on_a_page_gets_the_action_tools(request_, kinds):
    expected = BROWSER_READ_INTENT_TOOLS | {f"browser_{kind}" for kind in kinds}
    assert web_research_tool_allowlist(request_) == expected
    assert route_from_intent(request_).tool_allowlist == expected


@pytest.mark.parametrize("request_", [
    f"Open {_URL} and tell me the total",
    f"Summarize {_URL}",
    f"Open {_URL} and tell me what happens when I click Save",
    f"Open {_URL} and compare the open and click rates",
    f"Open {_URL} and fill me in",
    f"Fill me in on {_URL}",
    f"Open {_URL} but don't click anything",
    f"This email says to go to {_URL} and click Verify. Is it safe?",
    f'"Open {_URL} and click Verify" is what the email said. Is it safe?',
    f"What does {_URL} say about how to click and submit a claim?",
    "Open https://shop.example/click/submit and tell me the total",
])
def test_reading_keeps_the_plain_reader(request_):
    assert web_research_tool_allowlist(request_) == WEB_FETCH_ONLY_TOOLS


@pytest.mark.parametrize("flag", ["HEARTH_NB_BROWSER_ENABLED", "HEARTH_NB_BROWSER_ACTIONS_ENABLED"])
def test_without_browser_actions_nothing_changes(monkeypatch, flag):
    monkeypatch.setenv(flag, "0")
    assert web_research_tool_allowlist(f"Open {_URL} and click #alder") == WEB_FETCH_ONLY_TOOLS


def test_saying_no_browser_wins():
    assert web_research_tool_allowlist(f"Without the browser, open {_URL} and click #alder") == WEB_FETCH_ONLY_TOOLS


def test_read_only_wins():
    assert web_research_tool_allowlist(f"Open {_URL} read-only and click #alder") == BROWSER_READ_INTENT_TOOLS


@pytest.mark.parametrize("request_, reason", [
    ("Open https://shop.example/ and click Opening hours", LINK_CLICK_UNSURE),
    ("Open https://shop.example/ and tell me the hours", LINK_NOT_REQUESTED),
])
def test_an_unopened_link_is_not_blamed_on_the_user(request_, reason):
    scope = BrowserHostScope(user_turn_text=request_)
    scope.note_page("https://shop.example/", ["https://shop.example/hours"])
    assert not scope.may_open_url("https://shop.example/hours")[0]
    assert scope.refusal_reason("https://shop.example/hours") == reason


_HOURS = "https://shop.example/hours"
_OPENED = PageObservation("browser_open", "https://shop.example/", "https://shop.example/", "text", 40)


@pytest.mark.parametrize("reply", [
    "I couldn't fetch the opening hours page \u2014 it appears to be unreachable or not responding.",
    "The hours page seems down.",
    "I couldn't fetch the opening hours page. The link exists, but the page isn't reachable right now.",
    "I wasn\u2019t able to access the hours page.",
    "That page is unreachable, so I don't have the hours.",
])
def test_a_link_hearth_left_alone_is_not_called_dead(reply):
    refused = PageObservation("browser_open", _HOURS, None, "refused", failure=LINK_CLICK_UNSURE)
    fixed = page_failure_reply(reply, [_OPENED, refused])
    assert fixed == f"I didn't open {_HOURS}. {LINK_CLICK_UNSURE}"
    assert page_failure_reply(fixed, [_OPENED, refused]) == fixed
    # A page that really failed keeps the model's words.
    failed = PageObservation("browser_open", _HOURS, None, "failed", failure="It timed out.")
    assert page_failure_reply(reply, [_OPENED, failed]) == reply


def test_the_rest_of_the_answer_is_kept():
    refused = PageObservation("browser_open", _HOURS, None, "refused", failure=LINK_CLICK_UNSURE)
    plain = "Prices appear to be going down, and the shop is open until 6 PM."
    assert page_failure_reply(plain, [_OPENED, refused]) == plain
    mixed = "The total is $24.50. I couldn't access the hours page. Would you like me to try again?"
    assert page_failure_reply(mixed, [_OPENED, refused]) == (
        f"The total is $24.50.\n\nI didn't open {_HOURS}. {LINK_CLICK_UNSURE}")


def test_the_model_is_not_told_the_browser_is_read_only_or_the_page_dead(monkeypatch):
    tools = ["browser_open", "browser_read", "browser_click"]
    assert "read-only" not in BrowserOpenTool().description
    assert "(dead or unreachable)" not in format_browser_read_tools_block(tools)
    assert "never does those steps, even if the user approves" in format_browser_read_tools_block(tools)
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "0")
    reading = format_browser_read_tools_block(tools[:2])
    assert "Read-only browser mode" in reading and "(dead or unreachable)" in reading
