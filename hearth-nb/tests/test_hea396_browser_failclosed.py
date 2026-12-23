"""HEA-396: browser action_verify fail-closed edges left over from HEA-282."""

from __future__ import annotations

import pytest

from hearth_nb.action_verify import MSG_WEB, classify_tool_result
from hearth_nb.browser.content import wrap_browser_page_for_tool
from hearth_nb.browser.evidence import PageObservation
from hearth_nb.finalize_reply import finalize_turn_reply

_URL = "https://example.com"
_PROMPT = f"Open {_URL} in your browser and tell me what links are on it."
_NO_LINKS = "There are no links on this page."


@pytest.fixture(autouse=True)
def _browser_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")


def _opened():
    page = wrap_browser_page_for_tool(_URL, "Documentation example domain")
    return page, classify_tool_result("browser_open", f"Opened {_URL}\n\n{page}")


def _turn_links_unavailable_then_read():
    page, opened = _opened()
    unavailable = classify_tool_result("browser_find_links", "Links unavailable on this page")
    read = classify_tool_result("browser_read", page)
    obs = [
        PageObservation("browser_open", _URL, _URL, "text", 30, 0),
        PageObservation("browser_find_links", _URL, _URL, "text", 0, 0),
        PageObservation("browser_read", _URL, _URL, "text", 30, 0),
    ]
    return [opened, unavailable, read], obs


@pytest.mark.parametrize(
    "reply",
    [
        _NO_LINKS,
        "The page has no links.",
        "This page doesn't have any links.",
        "It contains zero links.",
        "I found the page without links.",
    ],
)
def test_unavailable_links_then_read_does_not_back_a_no_links_claim(reply: str) -> None:
    records, obs = _turn_links_unavailable_then_read()
    assert finalize_turn_reply(_PROMPT, reply, tool_results=records, page_observations=obs) == MSG_WEB


def test_unavailable_links_then_read_keeps_an_unrelated_page_answer() -> None:
    records, obs = _turn_links_unavailable_then_read()
    reply = "The page is a documentation example domain."
    out = finalize_turn_reply(_PROMPT, reply, tool_results=records, page_observations=obs)
    assert out == reply


def _turn_zero_links_then_failed_extract():
    _page, opened = _opened()
    zero = classify_tool_result("browser_find_links", "No links found on the page.")
    failed = classify_tool_result("browser_extract", "TOOL_ERROR: browser_extract found no matching text.")
    assert failed.status != "ok"
    obs = [
        PageObservation("browser_open", _URL, _URL, "text", 30, 0),
        PageObservation("browser_find_links", _URL, _URL, "text", 0, 0),
        PageObservation("browser_extract", _URL, _URL, "failed", 0, 0),
    ]
    return [opened, zero, failed], obs


def test_invented_url_after_zero_links_and_failed_extract_fails_closed() -> None:
    records, obs = _turn_zero_links_then_failed_extract()
    out = finalize_turn_reply(
        _PROMPT, "Here is a link: https://elsewhere.example/details", tool_results=records, page_observations=obs
    )
    assert out == MSG_WEB


def test_invented_url_after_zero_links_without_a_failure_still_answers_no_links() -> None:
    _page, opened = _opened()
    zero = classify_tool_result("browser_find_links", "No links found on the page.")
    obs = [
        PageObservation("browser_open", _URL, _URL, "text", 30, 0),
        PageObservation("browser_find_links", _URL, _URL, "text", 0, 0),
    ]
    out = finalize_turn_reply(
        _PROMPT, "Here is a link: https://elsewhere.example/details",
        tool_results=[opened, zero], page_observations=obs,
    )
    assert out == _NO_LINKS
