"""HEA-252: drop empty claims after stripping invented document numbers."""

from __future__ import annotations

import re

import pytest
from hearth_nb_dev.test_quality.documents_roundtrip import grade_document_reply_no_invented_strings
from hearth_nb.documents.grounding import (
    _HONEST_MISS,
    enforce_document_answer_grounding,
    invented_document_strings,
    reply_is_dangling_claim,
    strip_invented_document_content,
    suspect_strings_in_reply,
)

# Origin/main harvest reference (flag-off parity).
_MAIN_ALNUM_RUN = re.compile(
    r"(?<![A-Za-z0-9])([A-Za-z0-9][A-Za-z0-9_-]{6,}[A-Za-z0-9])(?![A-Za-z0-9])"
)
_MAIN_LABELED_QUOTED = re.compile(
    r"(?i)\b(?:token|secret|api[_ -]?key|password|needle|id)\s*(?:string|value)?\s*"
    r"[:=]\s*[\"']([^\"']{4,})[\"']"
)
_MAIN_LABELED_BARE = re.compile(
    r"(?i)\b(?:token|secret|api[_ -]?key|password|needle|id)\s*(?:string|value)?\s*[:=]\s*"
    r"([A-Za-z0-9][A-Za-z0-9._-]{3,})"
)
_MAIN_NUMBER = re.compile(r"(?<!\d)(\d{2,})(?!\d)")


def _main_branch_suspect_strings(reply: str) -> list[str]:
    """Copy of origin/main suspect_strings_in_reply for regression checks."""
    from hearth_nb.documents.grounding import _looks_token_like

    text = reply or ""
    found: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        key = raw.casefold()
        if key in seen or len(raw) < 4:
            return
        seen.add(key)
        found.append(raw)

    for match in _MAIN_ALNUM_RUN.finditer(text):
        candidate = match.group(1)
        if _looks_token_like(candidate):
            add(candidate)
    for match in _MAIN_LABELED_QUOTED.finditer(text):
        add(match.group(1))
    for match in _MAIN_LABELED_BARE.finditer(text):
        add(match.group(1))
    for match in _MAIN_NUMBER.finditer(text):
        add(match.group(1))
    return found


_NEEDLE = "hearth-roundtrip-doc-pdf"


@pytest.fixture
def hea252_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_DOC_GROUNDING_EMPTY_CLAIMS_ENABLED", "1")


def test_invented_four_digit_answer_line_gives_honest_miss(
    hea252_enabled: None,
) -> None:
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


def test_short_invented_number_stripped_for_number_question(
    hea252_enabled: None,
) -> None:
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


@pytest.mark.parametrize(
    ("doc", "reply", "user_text", "digit"),
    [
        ("There are 99 widgets in stock.", "9", "How many widgets?", "9"),
        ("Room 30 is reserved.", "3", "What number is the room?", "3"),
        ("Measured value 12.5 meters.", "12", "What number is listed?", "12"),
    ],
)
def test_numeric_substring_not_grounded_in_longer_number(
    hea252_enabled: None,
    doc: str,
    reply: str,
    user_text: str,
    digit: str,
) -> None:
    invented = invented_document_strings(
        reply, document_excerpt=doc, user_text=user_text
    )
    assert digit in invented


def test_bare_count_in_question_does_not_enable_short_digit_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without 'how many' / 'what number', short digits stay out of suspect list (flag on)."""
    monkeypatch.setenv("HEARTH_NB_DOC_GROUNDING_EMPTY_CLAIMS_ENABLED", "1")
    doc = "The warehouse holds 5 crates."
    reply = "There are 9 crates."
    invented = invented_document_strings(
        reply,
        document_excerpt=doc,
        user_text="What is the crate count in the summary?",
    )
    assert "9" not in invented


def test_mixed_line_trims_leading_answer_is_boilerplate(hea252_enabled: None) -> None:
    doc = f"Recorded token: {_NEEDLE}"
    reply = f"The answer is, the token is {_NEEDLE}, batch 4242."
    out, retry = enforce_document_answer_grounding(
        reply, document_excerpt=doc, user_text="What token?"
    )
    assert _NEEDLE in out
    assert "4242" not in out
    assert out.lower().startswith("the token")
    assert "answer is" not in out.lower()
    assert retry is False


def test_cyrillic_reply_does_not_crash_grounding(hea252_enabled: None) -> None:
    doc = "Latin only document text."
    reply = "Ответ: 7 пунктов."
    out, retry = enforce_document_answer_grounding(
        reply, document_excerpt=doc, user_text="How many items?"
    )
    assert isinstance(out, str)
    assert retry is False


@pytest.mark.parametrize(
    ("doc", "reply"),
    [
        ("Invoice total $12.50.", "$12.50"),
        ("Balance -$12.50 outstanding.", "-$12.50"),
        ("List price $42.50 per unit.", "$42.50"),
    ],
)
def test_currency_decimal_not_treated_as_invented(
    hea252_enabled: None, doc: str, reply: str
) -> None:
    invented = invented_document_strings(
        reply, document_excerpt=doc, user_text="How much?"
    )
    assert invented == []


def test_comma_grouped_number_grounds_plain_form(hea252_enabled: None) -> None:
    doc = "Inventory count 1,200 widgets."
    reply = "There are 1200 widgets."
    invented = invented_document_strings(
        reply, document_excerpt=doc, user_text="How many widgets?"
    )
    assert "1200" not in invented


def test_short_digit_not_grounded_in_comma_grouped_corpus(hea252_enabled: None) -> None:
    doc = "Inventory count 1,200 widgets."
    reply = "There are 200 widgets."
    invented = invented_document_strings(
        reply, document_excerpt=doc, user_text="How many widgets?"
    )
    assert "200" in invented


def test_flag_off_numeric_substring_grounding_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exact-token corpus rule is flag-on only; flag-off keeps substring matching."""
    monkeypatch.delenv("HEARTH_NB_DOC_GROUNDING_EMPTY_CLAIMS_ENABLED", raising=False)
    doc = "Measured value 12.5 meters."
    reply = "12"
    invented = invented_document_strings(
        reply, document_excerpt=doc, user_text="What number is listed?"
    )
    assert "12" not in invented


@pytest.mark.parametrize(
    "reply",
    [
        "The list price is 12.50 per unit.",
        "Invoice total $42.50 due today.",
        "We shipped 1,200 widgets last quarter.",
        "The answer is 4242.",
        "Authenticate with HEARTH-TOKEN-1234 please.",
    ],
)
def test_flag_off_suspect_harvest_matches_main_branch(
    monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    monkeypatch.delenv("HEARTH_NB_DOC_GROUNDING_EMPTY_CLAIMS_ENABLED", raising=False)
    assert suspect_strings_in_reply(
        reply, user_text="ignored"
    ) == _main_branch_suspect_strings(reply)


def test_dotted_numeric_run_harvested_as_one_suspect(hea252_enabled: None) -> None:
    reply = "Use build 9.9.9 instead."
    suspects = suspect_strings_in_reply(reply, user_text="What version?")
    assert "9.9.9" in suspects
    assert "9" not in suspects


def test_dotted_version_in_doc_grounds_reply(hea252_enabled: None) -> None:
    doc = "Current release is v1.2.3 on all hosts."
    reply = "The deployed version is 1.2.3."
    invented = invented_document_strings(
        reply, document_excerpt=doc, user_text="What version is deployed?"
    )
    assert "1.2.3" not in invented


def test_invented_dotted_numeric_run_flagged(hea252_enabled: None) -> None:
    doc = "No semver in this file."
    reply = "You should upgrade to 9.9.9 immediately."
    invented = invented_document_strings(
        reply, document_excerpt=doc, user_text="What version should I use?"
    )
    assert "9.9.9" in invented


@pytest.mark.parametrize(
    "reply",
    [
        "The total of the sales column is.",
        "The totals are.",
        "The prior balance was:",
    ],
)
def test_dangling_claim_lines_detected_when_flag_on(
    hea252_enabled: None, reply: str
) -> None:
    assert reply_is_dangling_claim(reply)


@pytest.mark.parametrize(
    "reply",
    [
        "That's what I was thinking of.",
        "Which one are you thinking of?",
        "that is what it is",
        "here you are",
        "A trailing fragment of.",
    ],
)
def test_ordinary_sentences_not_dangling_claims(
    hea252_enabled: None, reply: str
) -> None:
    assert not reply_is_dangling_claim(reply)


def test_dangling_sales_column_total_gives_honest_miss_without_retry(
    hea252_enabled: None,
) -> None:
    doc = (
        "SPREADSHEET_HANDLE=thread\n"
        "Columns: Month, Sales (numeric values are not inlined).\n"
    )
    reply = "The total of the sales column is."
    user_text = "What is the total of the sales column?"
    out, retry = enforce_document_answer_grounding(
        reply,
        document_excerpt=doc,
        user_text=user_text,
        allow_retry=False,
    )
    assert out == _HONEST_MISS
    assert retry is False
    ok, reason = grade_document_reply_no_invented_strings(
        out,
        document_text=doc,
        user_text=user_text,
        required_substrings=["could not find"],
        forbid_substrings=["column is.", "9999"],
    )
    assert ok, reason


def test_invented_total_stripped_to_dangling_sales_column_phrase(
    hea252_enabled: None,
) -> None:
    doc = "SPREADSHEET_HANDLE=thread\nColumns: Month, Sales"
    reply = "The total of the sales column is 9999."
    user_text = "What is the total of the sales column?"
    out, retry = enforce_document_answer_grounding(
        reply,
        document_excerpt=doc,
        user_text=user_text,
        allow_retry=False,
    )
    assert out == _HONEST_MISS
    assert retry is False
    assert "9999" not in out


def test_dangling_claim_ignored_when_flag_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_DOC_GROUNDING_EMPTY_CLAIMS_ENABLED", raising=False)
    assert not reply_is_dangling_claim("The total of the sales column is.")
