"""HEA-334 routing for page links and named lists."""

import pytest

from hearth_nb.intent_router import TurnIntent, route_from_intent
from hearth_nb.tool_prepare import BROWSER_READ_INTENT_TOOLS, offered_tools_for_user_turn
from hearth_nb.turn_policy import user_message_asks_page_links

_AVAILABLE_TOOLS = sorted(BROWSER_READ_INTENT_TOOLS | {"read_list", "search_web"})


@pytest.mark.parametrize("lists_enabled", ["0", "1"])
@pytest.mark.parametrize(
    "prompt",
    [
        "List the links",
        "list the links",
        "what links are on this page",
        "Please list the links.",
        "Can you list all the links on this page?",
        "Show the links!",
        "Can you please show me the links on the page?",
        "What are the links on the page?",
        "Which links are on that page?",
    ],
)
def test_page_links_offer_only_browser_tools(monkeypatch, lists_enabled, prompt):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", lists_enabled)

    route = route_from_intent(prompt)
    assert route.turn_intent == TurnIntent.WEB_RESEARCH
    assert route.tool_allowlist == BROWSER_READ_INTENT_TOOLS
    assert set(offered_tools_for_user_turn(prompt, _AVAILABLE_TOOLS)) == BROWSER_READ_INTENT_TOOLS


@pytest.mark.parametrize("lists_enabled", ["0", "1"])
@pytest.mark.parametrize("prompt", ["List the links", "list the links", "what links are on this page"])
def test_browser_disabled_preserves_legacy_route(monkeypatch, lists_enabled, prompt):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", lists_enabled)

    named_list = lists_enabled == "1" and prompt.lower() == "list the links"
    expected_intent = TurnIntent.NAMED_LIST if named_list else TurnIntent.QUESTION_NO_TOOLS
    assert route_from_intent(prompt).turn_intent == expected_intent
    assert offered_tools_for_user_turn(prompt, _AVAILABLE_TOOLS) == (["read_list"] if named_list else [])


@pytest.mark.parametrize(
    "prompt",
    [
        "list my groceries",
        "show my shopping list",
        "list the groceries",
        "what's on my grocery list",
        "list my links",
        "list the links list",
        "show my links list",
        "Show links",
        "Show all links",
        "show me links",
        "list links",
        "List all links",
    ],
)
def test_named_lists_still_offer_read_list(monkeypatch, prompt):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", "1")

    assert not user_message_asks_page_links(prompt)
    assert route_from_intent(prompt).turn_intent == TurnIntent.NAMED_LIST
    assert offered_tools_for_user_turn(prompt, _AVAILABLE_TOOLS) == ["read_list"]


@pytest.mark.parametrize(
    "prompt",
    [
        "what links are available?",
        "which links?",
        "what are the links?",
        "what links are on my page?",
        "list the links on https://example.com",
        "https://example.com\nList the links",
        "list the links and open the first one",
        "show the links. Then summarize the page.",
        "Don't list the links",
    ],
)
def test_page_links_cue_requires_a_standalone_request(prompt):
    assert not user_message_asks_page_links(prompt)
