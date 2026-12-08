"""HEA-252: drop empty claims after stripping invented document numbers."""

from __future__ import annotations

import pytest

from hearth_nb.documents.grounding import (
    _HONEST_MISS,
    enforce_document_answer_grounding,
    invented_document_strings,
    strip_invented_document_content,
)

_NEEDLE = "hearth-roundtrip-doc-pdf"


@pytest.fixture
def hea252_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_DOC_GROUNDING_EMPTY_CLAIMS_ENABLED", "1")


def test_invented_four_digit_answer_line_gives_honest_miss(hea252_enabled: None) -> None:
    doc = f"Recorded token: {_NEEDLE}"
    reply = "The answer is 4242."
    out, retry = enforce_document_answer_grounding(
        reply, document_excerpt=doc, user_text="What number is listed?"
    )
    assert out == _HONEST_MISS
    assert retry is False


def test_all_invented_short_reply_gives_honest_miss(hea252_enabled: None) -> None:
    doc = "No quantities listed here."
    reply = "42"
    out, retry = enforce_document_answer_grounding(
        reply, document_excerpt=doc, user_text="How many items?"
    )
    assert out == _HONEST_MISS
    assert retry is False


def test_short_number_present_in_document_is_kept(hea252_enabled: None) -> None:
    doc = "The warehouse holds 5 crates."
    reply = "The count is 5."
    out, retry = enforce_document_answer_grounding(
        reply, document_excerpt=doc, user_text="What is the count?"
    )
    assert "5" in out
    assert retry is False
    assert "could not find" not in out.lower()


def test_short_invented_number_stripped_for_number_question(hea252_enabled: None) -> None:
    doc = "The warehouse holds 5 crates."
    reply = "There are 9 crates."
    invented = invented_document_strings(
        reply, document_excerpt=doc, user_text="How many crates?"
    )
    assert "9" in invented
    stripped = strip_invented_document_content(reply, invented)
    assert "9" not in stripped
    assert "5" in stripped or "crates" in stripped.lower()


def test_mixed_lines_keep_grounded_content_when_flag_on(hea252_enabled: None) -> None:
    doc = f"Recorded token: {_NEEDLE}"
    reply = f"The token in the file is {_NEEDLE}, batch 4242."
    out, retry = enforce_document_answer_grounding(
        reply, document_excerpt=doc, user_text="What token?"
    )
    assert _NEEDLE in out
    assert "4242" not in out
    assert "batch" in out
    assert retry is False


def test_flag_off_leaves_empty_claim_after_invented_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HEARTH_NB_DOC_GROUNDING_EMPTY_CLAIMS_ENABLED", raising=False)
    doc = f"Recorded token: {_NEEDLE}"
    reply = "The answer is 4242."
    out, retry = enforce_document_answer_grounding(
        reply, document_excerpt=doc, user_text="What number?"
    )
    assert out == "The answer is."
    assert retry is False


def test_flag_off_does_not_detect_three_digit_number_without_corpus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HEARTH_NB_DOC_GROUNDING_EMPTY_CLAIMS_ENABLED", raising=False)
    doc = "No numbers."
    reply = "999"
    invented = invented_document_strings(
        reply, document_excerpt=doc, user_text="How many?"
    )
    assert invented == []