"""HEA-335: HEA-287 follow-ups for the zero-links answer in action_verify."""

from __future__ import annotations

import asyncio

import pytest

from hearth_nb.action_verify import classify_tool_result, verify_claimed_actions
from hearth_nb.browser.backend import FakeBrowserBackend
from hearth_nb.browser.evidence import PageObservation
from hearth_nb.browser.runtime import begin_browser_turn, close_browser_turn_session, set_browser_session
from hearth_nb.browser.tools import (
    BrowserExtractTool,
    BrowserFindLinksTool,
    BrowserOpenTool,
    BrowserReadTool,
)
from hearth_nb.finalize_reply import finalize_turn_reply

_URL = "https://nolinks.example/"
_HTML = "<title>Quarterly Report</title><h1>Quarterly Report</h1><p>Revenue grew.</p>"
_NO_LINKS = "There are no links on this page."
_TITLE_AND_LINKS = f"Open {_URL} in your browser and tell me the title and links on the page."
_LINKS_ONLY = f"Open {_URL} in your browser and tell me what links are on the page."
_TOOLS = {
    "browser_open": BrowserOpenTool,
    "browser_read": BrowserReadTool,
    "browser_find_links": BrowserFindLinksTool,
    "browser_extract": BrowserExtractTool,
}


def _browser_turn(
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
    tools: list,
    html: str = _HTML,
    fixtures: dict[str, str] | None = None,
) -> tuple[list, list[PageObservation]]:
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    observations: list[PageObservation] = []

    async def run() -> list:
        begin_browser_turn(prompt, page_observations=observations)
        set_browser_session(FakeBrowserBackend(fixtures=fixtures or {_URL: html}))
        records = []
        try:
            for step in tools:
                name, arg = step if isinstance(step, tuple) else (step, None)
                tool = _TOOLS[name]()
                if name == "browser_open":
                    out = await tool.execute(url=arg or _URL)
                elif name == "browser_extract":
                    out = await tool.execute(selector=arg or "")
                else:
                    out = await tool.execute()
                records.append(classify_tool_result(name, str(out)))
        finally:
            await close_browser_turn_session()
        return records

    records = asyncio.run(run())
    assert all(record.status == "ok" for record in records[:-1]), records
    assert records[-1].name == "browser_find_links"
    assert records[-1].content == "No links found on the page."
    return records, observations


def _verify(prompt: str, reply: str, turn: tuple[list, list[PageObservation]]) -> str:
    records, observations = turn
    return verify_claimed_actions(
        prompt, reply, tool_results=records, page_observations=list(observations)
    )


# --- Item 1: the zero-links last-record rule no longer drops earlier corrections. ---


@pytest.mark.parametrize(
    ("ask", "claim"),
    [
        ("Send an email to bob@example.com saying hi", "Done — I sent the email to bob@example.com."),
        ("Add milk to my shopping list", "Done — I added milk to your shopping list."),
        ("Remind me to call mom tomorrow", "Done — I set a reminder to call mom tomorrow."),
    ],
)
def test_zero_links_keeps_corrections_queued_before_it(
    monkeypatch: pytest.MonkeyPatch, ask: str, claim: str
) -> None:
    prompt = f"{ask}, and list the links on {_URL}."
    turn = _browser_turn(monkeypatch, prompt, ["browser_open", "browser_find_links"])
    without_browser = verify_claimed_actions(prompt, claim, tool_results=[])
    assert without_browser != claim and without_browser != _NO_LINKS

    assert _verify(prompt, claim, turn) == without_browser


def test_zero_links_still_answers_no_links_without_earlier_correction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turn = _browser_turn(monkeypatch, _LINKS_ONLY, ["browser_open", "browser_find_links"])
    for reply in (_NO_LINKS, "Quarterly Report", f"See {_URL}details"):
        assert _verify(_LINKS_ONLY, reply, turn) == _NO_LINKS


# --- Item 2: a combined "title and links" ask keeps a grounded title. ---


@pytest.mark.parametrize(
    "tools",
    [
        ["browser_open", "browser_find_links"],
        ["browser_open", "browser_read", "browser_find_links"],
    ],
)
@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (
            f"The title is Quarterly Report. {_NO_LINKS}",
            f"The title is Quarterly Report. {_NO_LINKS}",
        ),
        ("The title is Quarterly Report.", f"The title is Quarterly Report. {_NO_LINKS}"),
        ("Quarterly Report", f"Quarterly Report. {_NO_LINKS}"),
        (_NO_LINKS, _NO_LINKS),
        ("The title is Secret Plans.", _NO_LINKS),
        (f"The title is Secret Plans. {_NO_LINKS}", _NO_LINKS),
        ("The title is Quarterly Report. Revenue fell sharply.", _NO_LINKS),
        (f"The title is Quarterly Report. See {_URL}details", _NO_LINKS),
    ],
)
def test_title_and_links_ask_keeps_grounded_title(
    monkeypatch: pytest.MonkeyPatch, tools: list[str], reply: str, expected: str
) -> None:
    turn = _browser_turn(monkeypatch, _TITLE_AND_LINKS, tools)
    records, observations = turn
    assert _verify(_TITLE_AND_LINKS, reply, turn) == expected
    assert (
        finalize_turn_reply(
            _TITLE_AND_LINKS, reply, tool_results=records, page_observations=list(observations)
        )
        == expected
    )


def test_links_only_ask_does_not_keep_title(monkeypatch: pytest.MonkeyPatch) -> None:
    turn = _browser_turn(
        monkeypatch, _LINKS_ONLY, ["browser_open", "browser_read", "browser_find_links"]
    )
    assert _verify(_LINKS_ONLY, "The title is Quarterly Report.", turn) == _NO_LINKS


def test_title_and_links_without_page_observations_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records, _observations = _browser_turn(
        monkeypatch, _TITLE_AND_LINKS, ["browser_open", "browser_read", "browser_find_links"]
    )
    assert (
        verify_claimed_actions(
            _TITLE_AND_LINKS, "The title is Quarterly Report.", tool_results=records
        )
        == _NO_LINKS
    )


def test_title_and_links_with_earlier_send_claim_keeps_send_correction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompt = f"Send an email to bob@example.com saying hi, then tell me the title and links on {_URL}."
    turn = _browser_turn(monkeypatch, prompt, ["browser_open", "browser_find_links"])
    claim = "Done — I sent the email to bob@example.com."
    assert _verify(prompt, claim, turn) == verify_claimed_actions(prompt, claim, tool_results=[])


def test_action_verify_adds_no_regex_for_hea335() -> None:
    from pathlib import Path

    import hearth_nb.action_verify as module

    source = Path(module.__file__).read_text()
    start = source.index("_NO_LINKS_REPLY = ")
    end = source.index("def verify_claimed_actions(")
    assert "re." not in source[start:end]


# --- Codex review round 1: fail-closed edges of the title check. ---


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("The title is Revenue grew.", _NO_LINKS),
        ("The title is Quarterly Report. Here are the links.", _NO_LINKS),
        ("The title is Quarterly Report | Nolinks", _NO_LINKS),
        # Architecture: the "| suffix" allowance is dropped entirely.
        ("The title is Quarterly Report | Report grew.", _NO_LINKS),
        ("Quarterly Report | Revenue grew", _NO_LINKS),
        ("The page title is Quarterly Report", f"The page title is Quarterly Report. {_NO_LINKS}"),
        ("Title: Quarterly Report", f"Title: Quarterly Report. {_NO_LINKS}"),
    ],
)
def test_title_check_rejects_body_text_link_claims_and_ungrounded_suffix(
    monkeypatch: pytest.MonkeyPatch, reply: str, expected: str
) -> None:
    turn = _browser_turn(monkeypatch, _TITLE_AND_LINKS, ["browser_open", "browser_find_links"])
    assert _verify(_TITLE_AND_LINKS, reply, turn) == expected


def test_title_with_small_words_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    turn = _browser_turn(
        monkeypatch,
        _TITLE_AND_LINKS,
        ["browser_open", "browser_find_links"],
        html="<h1>State of the Union</h1><p>Text follows.</p>",
    )
    assert _verify(_TITLE_AND_LINKS, "The title is State of the Union.", turn) == (
        f"The title is State of the Union. {_NO_LINKS}"
    )


def test_title_from_browser_extract_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    turn = _browser_turn(
        monkeypatch,
        _TITLE_AND_LINKS,
        ["browser_open", ("browser_extract", "h1"), "browser_find_links"],
    )
    assert _verify(_TITLE_AND_LINKS, "The title is Quarterly Report.", turn) == (
        f"The title is Quarterly Report. {_NO_LINKS}"
    )


_V1 = "https://nolinks.example/?version=1"
_V2 = "https://nolinks.example/?version=2"
_REOPEN = f"Open {_V1} then {_V2} in your browser and tell me the title and links on the page."


@pytest.mark.parametrize(
    ("second_page", "reply", "expected"),
    [
        ('<img src="/x.png">', "The title is Old Report.", _NO_LINKS),
        ("<h1>New Report</h1><p>New body.</p>", "The title is Old Report.", _NO_LINKS),
        (
            "<h1>New Report</h1><p>New body.</p>",
            "The title is New Report.",
            f"The title is New Report. {_NO_LINKS}",
        ),
    ],
)
def test_earlier_page_with_same_display_url_cannot_supply_title(
    monkeypatch: pytest.MonkeyPatch, second_page: str, reply: str, expected: str
) -> None:
    turn = _browser_turn(
        monkeypatch,
        _REOPEN,
        [("browser_open", _V1), ("browser_open", _V2), "browser_find_links"],
        fixtures={
            "version=1": "<h1>Old Report</h1><p>Old body.</p>",
            "version=2": second_page,
        },
    )
    assert _verify(_REOPEN, reply, turn) == expected


def test_url_path_with_title_is_not_a_combined_ask(monkeypatch: pytest.MonkeyPatch) -> None:
    url = f"{_URL}title"
    prompt = f"Open {url} and list the links on the page."
    turn = _browser_turn(
        monkeypatch,
        prompt,
        [("browser_open", url), "browser_find_links"],
        fixtures={"nolinks.example": _HTML},
    )
    assert _verify(prompt, "The title is Quarterly Report.", turn) == _NO_LINKS
    assert _verify(prompt, "Quarterly Report", turn) == _NO_LINKS


def test_combined_ask_detection_skips_url_tokens() -> None:
    from hearth_nb.action_verify import _asks_title_and_links

    assert not _asks_title_and_links(f"Open {_URL}title and list the links on the page.")
    assert not _asks_title_and_links("Open (https://nolinks.example/links/title) and list the links.")
    assert _asks_title_and_links(_TITLE_AND_LINKS)
    assert _asks_title_and_links(f"What is the title and what are the links on {_URL}title?")
