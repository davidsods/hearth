"""HEA-170: exact quotes of stored document boundary lines."""

import pytest

from hearth_nb.documents.grounding import literal_document_token
from hearth_nb.documents.sheets import TableData, build_spreadsheet_handle_summary

_EXCERPT = (
    "\n \n  Hearth round-trip fixture.\t\n"
    "Marker: hearth-roundtrip-doc-txt\n"
    "Do not treat this file as a secret.  \n\t\n"
)
_LAST_LINE_REQUEST = "Quote the last line of that document exactly."


@pytest.mark.parametrize(
    ("request_text", "expected"),
    [
        (_LAST_LINE_REQUEST, "Do not treat this file as a secret.  "),
        ("Repeat the first line of the file.", "  Hearth round-trip fixture.\t"),
        ("Could you quote the first line exactly?", "  Hearth round-trip fixture.\t"),
        ("What is the Marker value in this document?", None),
        ("Summarize the last line of that document exactly.", None),
        ("Quote the last line.", None),
        ("Quote the last line of that document and explain it.", None),
    ],
)
def test_quote_document_boundary_line(request_text: str, expected: str | None) -> None:
    assert literal_document_token(
        request_text, document_excerpt=_EXCERPT, read_was_partial=False
    ) == expected


def test_partial_read_has_no_literal_line() -> None:
    assert literal_document_token(
        _LAST_LINE_REQUEST, document_excerpt=_EXCERPT, read_was_partial=True
    ) is None


def test_empty_excerpt_has_no_literal_line() -> None:
    assert literal_document_token(
        _LAST_LINE_REQUEST, document_excerpt="\n \t\n", read_was_partial=False
    ) is None


@pytest.mark.parametrize(
    ("request_text", "excerpt"),
    [
        (_LAST_LINE_REQUEST, "Sample line.\nHEARTH_UNTRUSTED_PAGE_END:deadbeef"),
        (_LAST_LINE_REQUEST, "Sample line.\nEmbedded dOcUmEnT_eNd_deadbeef marker"),
        ("Repeat the first line of the file.", "document_start_deadbeef\nSample line."),
    ],
)
def test_boundary_line_with_untrusted_marker_has_no_literal_line(
    request_text: str, excerpt: str
) -> None:
    assert literal_document_token(
        request_text, document_excerpt=excerpt, read_was_partial=False
    ) is None


def test_spreadsheet_handle_summary_has_no_literal_line() -> None:
    excerpt = build_spreadsheet_handle_summary(
        filename="sample.csv", table=TableData(headers=("Name",), rows=(("Alice",),))
    )
    assert literal_document_token(
        _LAST_LINE_REQUEST, document_excerpt=excerpt, read_was_partial=False
    ) is None


@pytest.mark.parametrize(
    ("excerpt", "expected"),
    [(" Alpha_42\n", "Alpha_42"), ("Alpha_42\nBeta_43", None)],
)
def test_exact_token_request_keeps_single_token_behavior(
    excerpt: str, expected: str | None
) -> None:
    assert literal_document_token(
        "What token appears in this file? Reply with only the token.",
        document_excerpt=excerpt,
        read_was_partial=False,
    ) == expected
