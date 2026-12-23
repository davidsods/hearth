"""HEA-397: link-only answer honesty follow-ups from HEA-329 (textless page listing /details and /other)."""

from __future__ import annotations

import pytest

from hearth_nb.action_verify import _link_only_answer_backed, classify_tool_result
from hearth_nb.browser.content import wrap_browser_page_for_tool
from hearth_nb.browser.evidence import PageObservation

_PAGE = "https://example.com"
_DETAILS = "https://example.com/details"
_OTHER = "https://example.com/other"
_DOTTED = "https://example.com/v1."


@pytest.fixture(autouse=True)
def _browser_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")


def _listing(*rows: tuple[str, str], tool: str = "browser_find_links"):
    body = "\n".join(f"- {label}: {href}" for label, href in rows)
    content = wrap_browser_page_for_tool(_PAGE, body)
    return classify_tool_result(tool, content)


def _turn(rows, *, extra_records=(), extra_obs=()):
    opened = classify_tool_result("browser_open", f"Opened {_PAGE}\n\n")
    records = [opened, _listing(*rows), *extra_records]
    obs = [
        PageObservation("browser_open", _PAGE, _PAGE, "no_text", 0, 0),
        PageObservation("browser_find_links", _PAGE, _PAGE, "no_text", 0, len(rows)),
        *extra_obs,
    ]
    return records, obs


def _backed(reply: str, rows=(("Details", _DETAILS), ("Other", _OTHER)), **kw) -> bool:
    records, obs = _turn(rows, **kw)
    return _link_only_answer_backed(reply, records, obs)


def test_plain_listed_links_are_still_backed() -> None:
    assert _backed(f"Here are the links: {_DETAILS} and {_OTHER}")
    assert _backed(f"- {_DETAILS}\n- {_OTHER}")
    assert _backed(f"[Link]({_DETAILS})\n[Link]({_OTHER})")
    assert _backed(f"<{_DETAILS}>")


@pytest.mark.parametrize(
    "reply",
    [
        f"{_DETAILS} links to {_OTHER}",
        f"{_DETAILS} points to {_OTHER}",
        f"{_DETAILS} is a link to {_OTHER}",
    ],
)
def test_invented_relationship_between_listed_links_is_not_backed(reply: str) -> None:
    assert not _backed(reply)


@pytest.mark.parametrize(
    "reply",
    [
        f"[Link]({_DETAILS}.)",
        f"<{_DETAILS},>",
        f"[Link]({_DETAILS},)",
    ],
)
def test_punctuation_inside_delimiters_is_part_of_the_url(reply: str) -> None:
    assert not _backed(reply)


def test_listed_url_that_really_ends_in_a_dot_is_backed() -> None:
    rows = (("Version", _DOTTED),)
    assert _backed(f"[Link]({_DOTTED})", rows=rows)
    assert _backed(f"<{_DOTTED}>", rows=rows)
    assert _backed(f"See {_DOTTED}", rows=rows)


def test_sentence_punctuation_after_a_bare_url_is_still_ignored() -> None:
    assert _backed(f"Here is a link: {_DETAILS}.")
    assert _backed(f"Found {_DETAILS}, {_OTHER}.")


@pytest.mark.parametrize("target", ["/", "/details", "//evil.example/x", "mailto:a@b.example", "#top"])
def test_relative_markdown_targets_are_not_backed(target: str) -> None:
    assert not _backed(f"[Link]({target})")
    assert not _backed(f"[Link]({_DETAILS}) and [Link]({target})")


def test_refused_later_open_keeps_the_listing_of_the_page_left_open() -> None:
    refused = classify_tool_result("browser_open", "BROWSER_REFUSED: navigation was refused")
    assert refused.status != "ok"
    obs = [PageObservation("browser_open", "https://other.example", None, "refused", 0, 0)]
    assert _backed(f"Here is a link: {_DETAILS}", extra_records=[refused], extra_obs=obs)


def test_successful_later_open_still_discards_the_old_listing() -> None:
    reopened = classify_tool_result("browser_open", f"Opened {_PAGE}\n\n")
    obs = [PageObservation("browser_open", _PAGE, _PAGE, "no_text", 0, 0)]
    assert not _backed(f"Here is a link: {_DETAILS}", extra_records=[reopened], extra_obs=obs)


def test_finalize_rejects_the_relationship_claim() -> None:
    from hearth_nb.finalize_reply import finalize_turn_reply

    records, obs = _turn((("Details", _DETAILS), ("Other", _OTHER)))
    out = finalize_turn_reply(
        f"Open {_PAGE} in your browser and list the links.",
        f"{_DETAILS} links to {_OTHER}",
        tool_results=records,
        page_observations=obs,
    )
    assert out != f"{_DETAILS} links to {_OTHER}"
