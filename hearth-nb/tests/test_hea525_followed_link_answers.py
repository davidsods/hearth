"""HEA-525: an answer read on a page Hearth reached by following a link is not replaced."""

from __future__ import annotations

import pytest

from hearth_nb.browser.backend import FakeBrowserBackend
from test_hea335_zero_links_followups import _verify
from test_hea416_general_browser import (  # noqa: F401  (flags: autouse browser flags, isolated HOME)
    LINKS,
    flags,
    opening,
    run_turn,
)

_NO_LINKS = "There are no links on this page."
_BASE = "https://archive.example/2026/"
_START, _INDEX, _ENTRY = (_BASE + name for name in ("start", "index", "entry"))
_PAGES = {
    _START: f'<h1>Archive</h1><a href="{_INDEX}">Collection index</a>',
    _INDEX: f'<h1>Collection index</h1><p>12 items</p><a href="{_ENTRY}">Featured entry</a>',
    _ENTRY: "<h1>Copper Kite Collection</h1><p>Admission is $24.50.</p>",
}
_HEADING_ASK = (
    f"Use your browser to open {_START}. Follow the links. Read them. Report back with the final heading."
)
_PRICE_ASK = f"Use your browser to open {_START}. Follow the links. Read them. Tell me the admission price."
_WALK = [opening(_START), LINKS, opening(_INDEX), LINKS, opening(_ENTRY), LINKS]
# The delivered reply for this output was only "There are no links on this page."
_TRACE_REPLY = (
    "I followed the links from the starting page through the collection index to the featured entry. "
    "The final heading is **Copper Kite Collection**."
)


def _walk(monkeypatch: pytest.MonkeyPatch, prompt: str = _HEADING_ASK, steps: list | None = None):
    """Tool results and page observations of a scripted turn through the real agent loop."""
    steps = steps or _WALK
    _reply, state, _exchanges, _deliveries = run_turn(
        monkeypatch, FakeBrowserBackend(fixtures=_PAGES), [*steps, "Done."], prompt=prompt
    )
    records = list(state.tool_results)
    assert [record.name for record in records] == [name for name, _args in steps]
    assert all(record.status == "ok" for record in records), records
    assert records[-1].content == "No links found on the page."
    return records, list(state.page_observations)


def test_trace_reply_is_delivered_by_the_full_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    reply, _state, _exchanges, deliveries = run_turn(
        monkeypatch, FakeBrowserBackend(fixtures=_PAGES), [*_WALK, _TRACE_REPLY], prompt=_HEADING_ASK
    )
    assert reply == _TRACE_REPLY
    assert deliveries == [_TRACE_REPLY]


@pytest.mark.parametrize(
    "reply",
    [
        _TRACE_REPLY,
        "After opening three pages in order, the final heading is Copper Kite Collection.",
        "I clicked through both links. The final heading on the featured entry page is Copper Kite Collection.",
        f"I ended on {_ENTRY}. The final heading: Copper Kite Collection.",
    ],
)
def test_heading_from_the_followed_page_is_delivered(monkeypatch: pytest.MonkeyPatch, reply: str) -> None:
    assert _verify(_HEADING_ASK, reply, _walk(monkeypatch)) == reply


def test_other_answers_from_the_followed_page_are_delivered(monkeypatch: pytest.MonkeyPatch) -> None:
    reply = f"Admission to the Copper Kite Collection costs $24.50, according to {_ENTRY}."
    assert _verify(_PRICE_ASK, reply, _walk(monkeypatch)) == reply


@pytest.mark.parametrize(
    "reply",
    [
        "I followed the links. The final heading is Secret Plans.",
        "I followed the links. The final heading is Collection index.",  # an earlier page's heading
        "I followed the links. Secret Plans is the final heading.",
        "I followed the links. The final heading is Copper Kite Collection, with links to other entries.",
        "I followed the links. The final heading is Copper Kite Collection. It lists three links.",
        f"The final heading is Copper Kite Collection. See {_BASE}next.",
    ],
)
def test_unbacked_claims_after_following_are_still_corrected(
    monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    assert _verify(_HEADING_ASK, reply, _walk(monkeypatch)) == _NO_LINKS


@pytest.mark.parametrize("reply", ["Admission is $99.", "The museum is closed."])
def test_unbacked_price_or_unrelated_answer_is_still_corrected(
    monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    assert _verify(_PRICE_ASK, reply, _walk(monkeypatch)) == _NO_LINKS


def test_page_not_reached_by_a_listed_link_is_still_corrected(monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = f"Use your browser to open {_START} and {_ENTRY}. Report back with the final heading."
    steps = [opening(_START), LINKS, opening(_ENTRY), LINKS]
    assert _verify(prompt, _TRACE_REPLY, _walk(monkeypatch, prompt, steps)) == _NO_LINKS


@pytest.mark.parametrize(
    "ask",
    [
        "Follow the links and list the links on the last page.",
        "Follow the links. Which links are on the final page? Also give me its heading.",
    ],
)
def test_asking_for_the_links_keeps_the_no_links_answer(monkeypatch: pytest.MonkeyPatch, ask: str) -> None:
    prompt = f"Use your browser to open {_START}. {ask}"
    assert _verify(prompt, _TRACE_REPLY, _walk(monkeypatch)) == _NO_LINKS
