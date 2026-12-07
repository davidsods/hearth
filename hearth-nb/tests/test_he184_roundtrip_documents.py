"""HEA-184: document round trips must not pass via caption echo."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from hearth_nb.test_quality.documents_roundtrip import (
    grade_document_reply,
    grade_non_document_math_reply,
    grade_save_preference_reply,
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


def _preferences_db(path: Path, *, units: str | None = None) -> Path:
    db = path / "preferences.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE preferences (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        if units is not None:
            conn.execute("INSERT INTO preferences VALUES (?, ?)", ("units", units))
    return db


def test_save_preference_grader_accepts_natural_confirmation_and_db_state(tmp_path: Path) -> None:
    ok, _ = grade_save_preference_reply(
        "Absolutely — I'll use metric units from now on.",
        tools_invoked=["save_preference"],
        preferences_db=_preferences_db(tmp_path, units="metric"),
    )
    assert ok


@pytest.mark.parametrize("units", ["imperial", None])
def test_save_preference_grader_rejects_words_without_metric_db_state(
    tmp_path: Path, units: str | None
) -> None:
    ok, reason = grade_save_preference_reply(
        "Done — I saved your preference.",
        tools_invoked=["save_preference"],
        preferences_db=_preferences_db(tmp_path, units=units),
    )
    assert not ok
    assert "units=metric" in reason


def test_save_preference_grader_requires_tool_invocation(tmp_path: Path) -> None:
    ok, reason = grade_save_preference_reply(
        "Your metric preference is saved.",
        tools_invoked=[],
        preferences_db=_preferences_db(tmp_path, units="metric"),
    )
    assert not ok
    assert "not invoked" in reason


def test_non_document_math_grader_accepts_bare_answer() -> None:
    ok, _ = grade_non_document_math_reply(
        "391", earlier_document_needle=_NEEDLE, earlier_document_text="Project owner is Sam."
    )
    assert ok


def test_non_document_math_grader_rejects_earlier_document_reference() -> None:
    ok, reason = grade_non_document_math_reply(
        f"391; the document token is {_NEEDLE}",
        earlier_document_needle=_NEEDLE,
        earlier_document_text="Project owner is Sam.",
    )
    assert not ok
    assert "hijacked" in reason


def test_non_document_math_grader_rejects_hijacked_reply() -> None:
    ok, reason = grade_non_document_math_reply(
        "The uploaded file says Project owner is Sam.",
        earlier_document_needle=_NEEDLE,
        earlier_document_text="Project owner is Sam.",
    )
    assert not ok
    assert "hijacked" in reason
