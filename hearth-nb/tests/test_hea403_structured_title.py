"""HEA-403: title claims are checked against the backend's document title, not parsed page text."""

from __future__ import annotations

import pytest

from hearth_nb.browser.backend import document_title_from_html

from test_hea335_zero_links_followups import (  # noqa: E402  (shared fixture helpers)
    _NO_LINKS,
    _TITLE_AND_LINKS,
    _browser_turn,
    _verify,
)

_TOOLS = ["browser_open", "browser_find_links"]


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<html><head><title>Plain</title></head><body>x</body></html>", "Plain"),
        ("<title>  Two\n  lines </title>", "Two lines"),
        ("<svg><title>Icon</title></svg><title>Real</title>", "Real"),  # document.title skips SVG titles
        ("<iframe><title>Frame</title></iframe><title>Outer</title>", "Outer"),
        ("<title>First</title><title>Second</title>", "First"),
        ("<h1>No title element</h1>", None),
        ("<title></title>", None),
        ("<title>" + "x" * 1000 + "</title>", "x" * 300),
    ],
)
def test_document_title_matches_document_dot_title(html: str, expected: str | None) -> None:
    assert document_title_from_html(html) == expected


def _html(title: str, heading: str, body: str = "Revenue grew.") -> str:
    return f"<title>{title}</title><h1>{heading}</h1><p>{body}</p>"


def test_title_containing_links_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    for title in ("FAQ: 10 Useful Links", "U.S. Golf Links Guide", "Links"):
        turn = _browser_turn(monkeypatch, _TITLE_AND_LINKS, _TOOLS, html=_html(title, title))
        reply = f"The title is {title}."
        assert _verify(_TITLE_AND_LINKS, reply, turn) == f"{reply} {_NO_LINKS}"


def test_link_claim_in_the_lead_in_still_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    turn = _browser_turn(monkeypatch, _TITLE_AND_LINKS, _TOOLS, html=_html("Useful Links", "Useful Links"))
    for reply in ("Here are the links: Useful Links", "The links are Useful Links."):
        assert _verify(_TITLE_AND_LINKS, reply, turn) == _NO_LINKS


def test_heading_cannot_verify_a_title_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    turn = _browser_turn(
        monkeypatch, _TITLE_AND_LINKS, _TOOLS, html=_html("Acme Corp | Reports", "Quarterly Report")
    )
    assert _verify(_TITLE_AND_LINKS, "The title is Quarterly Report.", turn) == _NO_LINKS
    assert _verify(_TITLE_AND_LINKS, "The title is Acme Corp | Reports.", turn) == (
        f"The title is Acme Corp | Reports. {_NO_LINKS}"
    )


def test_title_claim_must_match_exactly_not_as_a_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    turn = _browser_turn(monkeypatch, _TITLE_AND_LINKS, _TOOLS, html=_html("Quarterly Report", "Quarterly Report"))
    assert _verify(_TITLE_AND_LINKS, "The title is Quarterly.", turn) == _NO_LINKS
    assert _verify(_TITLE_AND_LINKS, "The title is Quarterly Report Draft.", turn) == _NO_LINKS


def test_title_made_of_lead_in_words_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    turn = _browser_turn(monkeypatch, _TITLE_AND_LINKS, _TOOLS, html=_html("The Page", "The Page"))
    assert _verify(_TITLE_AND_LINKS, "The title is The Page.", turn) == f"The title is The Page. {_NO_LINKS}"


def test_page_without_a_title_element_uses_the_text_prefix_check(monkeypatch: pytest.MonkeyPatch) -> None:
    turn = _browser_turn(
        monkeypatch, _TITLE_AND_LINKS, _TOOLS, html="<h1>State of the Union</h1><p>Text follows.</p>"
    )
    assert _verify(_TITLE_AND_LINKS, "The title is State of the Union.", turn) == (
        f"The title is State of the Union. {_NO_LINKS}"
    )
    assert _verify(_TITLE_AND_LINKS, "The title is Links to State of the Union.", turn) == _NO_LINKS
