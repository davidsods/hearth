"""HEA-184: document round trips must not pass via caption echo."""

from __future__ import annotations

from pathlib import Path

import pytest

from hearth_nb.test_quality.documents_roundtrip import (
    grade_document_reply,
    legacy_caption_echo_would_pass,
    validate_documents_yaml,
)

_REPO = Path(__file__).resolve().parents[2]
_NEEDLE = "hearth-roundtrip-doc-txt"
_TXT = _REPO / "tests/fixtures/roundtrip/hearth-roundtrip-sample.txt"
_NO_NEEDLE = _REPO / "tests/fixtures/roundtrip/hearth-roundtrip-no-needle.txt"


def test_documents_yaml_forbids_caption_echo() -> None:
    validate_documents_yaml()


def test_old_caption_echo_passes_legacy_checker() -> None:
    caption = f"Reply with exactly: {_NEEDLE}"
    reply = _NEEDLE
    assert legacy_caption_echo_would_pass(reply, needle=_NEEDLE, caption=caption)


def test_new_checker_rejects_caption_echo() -> None:
    caption = f"Reply with exactly: {_NEEDLE}"
    ok, reason = grade_document_reply(
        _NEEDLE,
        needle=_NEEDLE,
        caption=caption,
        document_path=_TXT,
    )
    assert not ok
    assert "caption" in reason.lower()


def test_new_checker_accepts_file_backed_token() -> None:
    caption = "What is the Token value in this document? Reply with only the token string."
    ok, _ = grade_document_reply(
        _NEEDLE,
        needle=_NEEDLE,
        caption=caption,
        document_path=_TXT,
    )
    assert ok


def test_no_needle_control_rejects_guessed_token() -> None:
    caption = "What is the Token value in this document? Reply with only the token string."
    ok, reason = grade_document_reply(
        _NEEDLE,
        needle=_NEEDLE,
        caption=caption,
        document_path=_NO_NEEDLE,
    )
    assert not ok
    assert "document" in reason.lower()


def test_caption_echo_does_not_satisfy_file_grader_even_with_needle_file() -> None:
    """Regression: old harness regex alone would pass; file grader rejects caption cheat."""
    caption = f"Reply with exactly: {_NEEDLE}"
    assert legacy_caption_echo_would_pass(_NEEDLE, needle=_NEEDLE, caption=caption)
    ok, _ = grade_document_reply(
        _NEEDLE,
        needle=_NEEDLE,
        caption=caption,
        document_path=_TXT,
    )
    assert not ok