"""HEA-282: HEA-227 browser read review minors.

* An honest "no links on the page" answer survives finalization when browser_find_links
  observed zero links, while a failed browser read still fails closed.
* Browser cues no longer over-match ("Open the site settings", "Use your browser history")
  and no longer under-match ("Could you open X in your browser?", "In your browser, open X").
* A browser-cued request to list the page links is not captured by named-list routing.
"""

from __future__ import annotations

import asyncio

import pytest

from hearth_nb.action_verify import MSG_WEB, classify_tool_result
from hearth_nb.browser.backend import FakeBrowserBackend
from hearth_nb.browser.evidence import PageObservation
from hearth_nb.browser.runtime import begin_browser_turn, close_browser_turn_session, set_browser_session
from hearth_nb.browser.tools import BrowserFindLinksTool, BrowserOpenTool, BrowserReadTool
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.intent_router import TurnIntent, classify_turn_intent
from hearth_nb.tool_prepare import BROWSER_READ_INTENT_TOOLS, offered_tools_for_user_turn
from hearth_nb.turn_policy import route_turn, user_message_wants_browser_read_turn

_POOL = [
    "browser_open",
    "browser_read",
    "browser_extract",
    "browser_find_links",
    "research_web_page",
    "search_web",
    "read_list",
]
_NO_LINKS_URL = "https://nolinks.example/"
_LINKS_URL = "https://links.example/"
_NO_LINKS_PROMPT = f"Open {_NO_LINKS_URL} in your browser and tell me what links are on the page."
_NO_LINKS_REPLY = "There are no links on this page."


@pytest.fixture
def browser_flag_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", "1")


def _run_browser_turn(prompt: str, url: str, html: str, tools: list[str]) -> tuple[list, list]:
    observations: list[PageObservation] = []

    async def run() -> list:
        begin_browser_turn(prompt, page_observations=observations)
        set_browser_session(FakeBrowserBackend(fixtures={url: html}))
        records = []
        try:
            for name in tools:
                if name == "browser_open":
                    out = await BrowserOpenTool().execute(url=url)
                elif name == "browser_find_links":
                    out = await BrowserFindLinksTool().execute()
                else:
                    out = await BrowserReadTool().execute()
                records.append(classify_tool_result(name, str(out)))
        finally:
            await close_browser_turn_session()
        return records

    return asyncio.run(run()), observations


@pytest.mark.parametrize(
    "reply",
    [
        "There are no links on this page.",
        "There are no links on the page.",
        "The page has no links.",
        "No links found on the page.",
        "This page contains no links.",
    ],
)
@pytest.mark.parametrize(
    "tools",
    [
        ["browser_open", "browser_find_links"],
        ["browser_open", "browser_find_links", "browser_read"],
        ["browser_open", "browser_read", "browser_find_links"],
    ],
)
def test_honest_zero_links_answer_survives_finalize(
    browser_flag_on: None, reply: str, tools: list[str]
) -> None:
    records, observations = _run_browser_turn(
        _NO_LINKS_PROMPT, _NO_LINKS_URL, "<p>A page with readable text.</p>", tools
    )
    links = next(r for r in records if r.name == "browser_find_links")
    assert links.status == "ok" and links.content == "No links found on the page."

    final = finalize_turn_reply(
        _NO_LINKS_PROMPT, reply, tool_results=records, page_observations=observations
    )
    assert final != MSG_WEB
    assert "no links" in final.lower()


def test_zero_links_find_links_result_is_reported_to_the_model(browser_flag_on: None) -> None:
    records, _ = _run_browser_turn(
        _NO_LINKS_PROMPT,
        _NO_LINKS_URL,
        "<p>A page with readable text.</p>",
        ["browser_open", "browser_find_links"],
    )
    assert [r.status for r in records] == ["ok", "ok"]


@pytest.mark.parametrize("reply", [_NO_LINKS_REPLY, "Here is a link: https://nolinks.example/details"])
def test_failed_browser_read_still_fails_closed(browser_flag_on: None, reply: str) -> None:
    # browser_find_links before browser_open is refused: the browser read failed.
    records, observations = _run_browser_turn(
        _NO_LINKS_PROMPT, _NO_LINKS_URL, "<p>A page with readable text.</p>", ["browser_find_links"]
    )
    assert records[0].status == "error"
    final = finalize_turn_reply(
        _NO_LINKS_PROMPT, reply, tool_results=records, page_observations=observations
    )
    assert final == MSG_WEB


def test_failed_browser_open_still_fails_closed(browser_flag_on: None) -> None:
    opened = classify_tool_result("browser_open", "TOOL_ERROR: Fetch failed.", outcome="failed")
    assert finalize_turn_reply(_NO_LINKS_PROMPT, _NO_LINKS_REPLY, tool_results=[opened]) == MSG_WEB


@pytest.mark.parametrize(
    "text",
    [
        "Could you open https://example.com in your browser?",
        "Can you open https://example.com in your browser and tell me the heading?",
        "Hey, open https://example.com in your browser",
        "Open https://example.com in my browser and tell me the title",
        "In your browser, open https://example.com and tell me the title",
        "Load https://example.com in your browser",
        "Pull up https://example.com in your browser",
        "Use your web browser to open https://example.com",
        "Use my browser to open https://example.com",
    ],
)
def test_natural_browser_requests_offer_browser_tools(browser_flag_on: None, text: str) -> None:
    assert user_message_wants_browser_read_turn(text)
    route = route_turn(text)
    assert route.turn_intent == TurnIntent.WEB_RESEARCH
    assert route.tool_allowlist == BROWSER_READ_INTENT_TOOLS
    assert set(offered_tools_for_user_turn(text, _POOL)) == BROWSER_READ_INTENT_TOOLS


@pytest.mark.parametrize(
    "text",
    [
        "Open the site settings",
        "Open the page settings in Safari",
        "Open the url shortener docs",
        "Open this page's source",
        "Read this site's privacy policy and summarize it",
        "Read this site map",
        "Read this site out loud",
        "Use your browser history to find that page",
        "Use your browser settings to block popups",
    ],
)
def test_non_browser_requests_do_not_offer_browser_tools(browser_flag_on: None, text: str) -> None:
    assert not user_message_wants_browser_read_turn(text)
    assert not set(offered_tools_for_user_turn(text, _POOL)).intersection(BROWSER_READ_INTENT_TOOLS)


@pytest.mark.parametrize(
    "text",
    [
        "Please open this page in the read-only browser",
        "Open the page and tell me the title",
        "Open this page for me and summarize it",
        "Open the page at https://example.com in your browser",
        "Open the site https://example.com",
        "Read this site: https://example.com",
        "Open it in the browser and tell me the title",
    ],
)
def test_existing_browser_cues_still_match(browser_flag_on: None, text: str) -> None:
    assert user_message_wants_browser_read_turn(text)


@pytest.mark.parametrize(
    "text",
    [
        "Use your browser to open https://links.example/ and list the links on the page.",
        "Open https://links.example/ in your browser and list the links on the page.",
        "Open https://links.example/ in your browser and show me the links.",
        "Use your browser to list the links on https://links.example/",
        "Open the site and list the links",
    ],
)
def test_browser_list_links_requests_are_not_named_list_reads(
    browser_flag_on: None, text: str
) -> None:
    assert classify_turn_intent(text) == TurnIntent.WEB_RESEARCH
    assert route_turn(text).tool_allowlist == BROWSER_READ_INTENT_TOOLS


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("list my groceries", TurnIntent.NAMED_LIST),
        ("list the links list", TurnIntent.NAMED_LIST),
        ("show my links list", TurnIntent.NAMED_LIST),
        ("list the links on https://example.com", TurnIntent.NAMED_LIST),
        ("Remove 'use your browser' from my work list", TurnIntent.NAMED_LIST),
    ],
)
def test_named_list_reads_stay_named_list(
    browser_flag_on: None, text: str, expected: TurnIntent
) -> None:
    assert classify_turn_intent(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Don't use your browser to open https://example.com and list the links",
        "Open https://example.com in your browser but don't list the links",
    ],
)
def test_negated_browser_link_requests_do_not_take_browser_links_route(
    browser_flag_on: None, text: str
) -> None:
    from hearth_nb.turn_policy import user_message_asks_page_links

    assert not user_message_asks_page_links(text)


def test_links_unavailable_after_open_stays_fail_closed_for_invented_link(browser_flag_on: None) -> None:
    from hearth_nb.browser.content import wrap_browser_page_for_tool

    url = "https://example.com"
    page = wrap_browser_page_for_tool(url, "Documentation example domain")
    opened = classify_tool_result("browser_open", "Opened " + url + "\n\n" + page)
    unavailable = classify_tool_result("browser_find_links", "Links unavailable on this page")
    assert unavailable.status == "error"
    observations = [
        PageObservation("browser_open", url, url, "text", 30, 0),
        PageObservation("browser_find_links", url, url, "text", 0, 0),
    ]
    prompt = f"Open {url} in your browser and tell me what links are on it."
    for reply in ("Here is a link: https://example.com/details", "[Details](https://example.com/details)"):
        final = finalize_turn_reply(
            prompt, reply, tool_results=[opened, unavailable], page_observations=observations
        )
        assert final == MSG_WEB


def test_invented_link_after_real_zero_links_still_answers_no_links(browser_flag_on: None) -> None:
    records, observations = _run_browser_turn(
        _NO_LINKS_PROMPT,
        _NO_LINKS_URL,
        "<p>A page with readable text.</p>",
        ["browser_open", "browser_read", "browser_find_links"],
    )
    final = finalize_turn_reply(
        _NO_LINKS_PROMPT,
        "Here is a link: https://elsewhere.example/details",
        tool_results=records,
        page_observations=observations,
    )
    assert final == _NO_LINKS_REPLY


@pytest.mark.parametrize(
    "text",
    [
        "Remove 'open the site and list the links' from my work list",
        "Add 'use your browser to list the links' to my todo list",
        'Remove "open the site and list the links" from my work list',
    ],
)
def test_quoted_browser_link_phrases_in_list_edits_stay_named_list(
    browser_flag_on: None, text: str
) -> None:
    assert classify_turn_intent(text) == TurnIntent.NAMED_LIST


@pytest.mark.parametrize(
    "text",
    ["Open this page again", "Open this page again and tell me the title", "Read this site again", "Open that page now"],
)
def test_browser_cues_with_trailing_adverbs_still_match(browser_flag_on: None, text: str) -> None:
    assert user_message_wants_browser_read_turn(text)


@pytest.mark.parametrize(
    "text",
    [
        "Can you explain what browser_opening means?",
        "What does browser_reader do?",
        "Never use my browser to open https://example.com and list the links",
        "Don't use my browser",
        "Read this site out loud",
    ],
)
def test_browser_word_mentions_do_not_select_browser_tools(browser_flag_on: None, text: str) -> None:
    assert not user_message_wants_browser_read_turn(text)
    assert not set(offered_tools_for_user_turn(text, _POOL)).intersection(BROWSER_READ_INTENT_TOOLS)


def test_invented_link_after_unavailable_links_and_later_read_fails_closed(
    browser_flag_on: None,
) -> None:
    from hearth_nb.browser.content import wrap_browser_page_for_tool

    url = "https://example.com"
    page = wrap_browser_page_for_tool(url, "Documentation example domain")
    opened = classify_tool_result("browser_open", "Opened " + url + "\n\n" + page)
    unavailable = classify_tool_result("browser_find_links", "Links unavailable on this page")
    read = classify_tool_result("browser_read", page)
    observations = [
        PageObservation("browser_open", url, url, "text", 30, 0),
        PageObservation("browser_find_links", url, url, "text", 0, 0),
        PageObservation("browser_read", url, url, "text", 30, 0),
    ]
    prompt = f"Open {url} in your browser and tell me what links are on it."
    final = finalize_turn_reply(
        prompt,
        "Here is a link: https://example.com/details",
        tool_results=[opened, unavailable, read],
        page_observations=observations,
    )
    assert final == MSG_WEB


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Open https://example.com/ in your browser and list the links. Actually, don't open it.",
            TurnIntent.NAMED_LIST,
        ),
        ("Do not use your web browser to open https://example.com and list the links", TurnIntent.NAMED_LIST),
        (
            'I wrote "open the site" and want you to list the links in my bookmarks list',
            TurnIntent.NAMED_LIST,
        ),
    ],
)
def test_cancelled_or_quoted_link_requests_keep_main_route(
    browser_flag_on: None, text: str, expected: TurnIntent
) -> None:
    assert classify_turn_intent(text) == expected
    assert not set(route_turn(text).tool_allowlist or ()).intersection(BROWSER_READ_INTENT_TOOLS)


@pytest.mark.parametrize("text", ["Open the sitemap", "In your browser, OpenTable reservations"])
def test_cue_word_boundaries(browser_flag_on: None, text: str) -> None:
    assert not user_message_wants_browser_read_turn(text)


@pytest.mark.parametrize(
    "text",
    [
        "Open https://example.com/?q=one in your browser",
        "Open https://example.com/a?b=c in your browser and tell me the title",
    ],
)
def test_browser_cue_accepts_urls_with_query_strings(browser_flag_on: None, text: str) -> None:
    assert user_message_wants_browser_read_turn(text)
    assert route_turn(text).tool_allowlist == BROWSER_READ_INTENT_TOOLS


def test_in_your_browser_cue_is_linear_on_long_whitespace() -> None:
    import time

    from hearth_nb.turn_policy import _BROWSER_READ_TURN

    start = time.perf_counter()
    _BROWSER_READ_TURN.search("In your browser" + " " * 20000 + "explain")
    assert time.perf_counter() - start < 1.0


@pytest.mark.parametrize(
    "text",
    [
        "Open https://example.com in your browserless setup",
        "Open https://example.com in the browserless mode",
        "In your browserless setup, open https://example.com",
    ],
)
def test_browserless_does_not_select_browser_tools(browser_flag_on: None, text: str) -> None:
    assert not user_message_wants_browser_read_turn(text)
    assert not set(offered_tools_for_user_turn(text, _POOL)).intersection(BROWSER_READ_INTENT_TOOLS)


@pytest.mark.parametrize(
    "text",
    [
        "Open https://example.com in your web browser",
        "Could you open https://example.com in the web browser?",
        "In your web browser, open https://example.com and tell me the title",
        "Open https://example.com in your web browser and list the links",
    ],
)
def test_web_browser_phrasing_selects_browser_tools(browser_flag_on: None, text: str) -> None:
    assert user_message_wants_browser_read_turn(text)
    assert classify_turn_intent(text) == TurnIntent.WEB_RESEARCH
    assert route_turn(text).tool_allowlist == BROWSER_READ_INTENT_TOOLS
