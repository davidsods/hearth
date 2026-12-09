"""HEA-184: document round trips must not pass via caption echo."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from hearth_nb.secret_redaction import redact_credentials

UNITS_METRIC_SAVE = ({"key": "units", "value": "metric"},)

from hearth_nb_dev.test_quality.documents_roundtrip import (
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


@pytest.fixture(autouse=True)
def _preference_turn_off_for_legacy_db_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "0")


def test_documents_yaml_forbids_caption_echo() -> None:
    validate_documents_yaml()


def test_roundtrip_text_marker_survives_credential_redaction() -> None:
    fixture_text = _TXT.read_text(encoding="utf-8")
    assert _NEEDLE in redact_credentials(fixture_text)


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


def _hearth_db(path: Path, *, units: str | None = None) -> Path:
    db = path / "hearth.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE preferences ("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL, "
            "source TEXT NOT NULL DEFAULT 'user', updated_at TEXT NOT NULL)"
        )
        if units is not None:
            conn.execute(
                "INSERT INTO preferences VALUES (?, ?, 'agent', '2026-01-01T00:00:00+00:00')",
                ("units", units),
            )
    return db


@pytest.mark.parametrize(
    "reply", ["Absolutely — I'll use metric units from now on.", "好，已保存。"]
)
def test_save_preference_grader_accepts_natural_confirmation_and_db_state(
    tmp_path: Path, reply: str
) -> None:
    ok, _ = grade_save_preference_reply(
        reply,
        tools_invoked=["save_preference"],
        preferences_db=tmp_path / "preferences.db",
        hearth_db=_hearth_db(tmp_path, units="metric"),
        save_calls=UNITS_METRIC_SAVE,
    )
    assert ok


def test_save_preference_grader_accepts_hearth_db_without_preferences_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "1")
    ok, reason = grade_save_preference_reply(
        "Absolutely — I'll use metric units from now on.",
        tools_invoked=["save_preference"],
        preferences_db=tmp_path / "preferences.db",
        hearth_db=_hearth_db(tmp_path, units="metric"),
        save_calls=UNITS_METRIC_SAVE,
    )
    assert ok, reason


def test_save_preference_grader_prefers_either_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "1")
    ok, reason = grade_save_preference_reply(
        "好，已保存。",
        tools_invoked=["save_preference"],
        preferences_db=_preferences_db(tmp_path, units="imperial"),
        hearth_db=_hearth_db(tmp_path, units="metric"),
        save_calls=UNITS_METRIC_SAVE,
    )
    assert ok, reason


def test_save_preference_grader_rejects_stale_preferences_db_when_turn_flag_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "1")
    ok, reason = grade_save_preference_reply(
        "Absolutely — I'll use metric units from now on.",
        tools_invoked=["save_preference"],
        preferences_db=_preferences_db(tmp_path, units="metric"),
        save_calls=UNITS_METRIC_SAVE,
    )
    assert not ok
    assert "hearth.db" in reason


@pytest.mark.parametrize(
    "reply", ["I could not save your preference.", "I couldn’t do that.", "Your preference was not saved."]
)
def test_save_preference_grader_rejects_denial_with_metric_db_state(
    tmp_path: Path, reply: str
) -> None:
    ok, reason = grade_save_preference_reply(
        reply,
        tools_invoked=["save_preference"],
        preferences_db=tmp_path / "preferences.db",
        hearth_db=_hearth_db(tmp_path, units="metric"),
        save_calls=UNITS_METRIC_SAVE,
    )
    assert not ok
    assert "confirmation" in reason


@pytest.mark.parametrize("units", ["imperial", None])
def test_save_preference_grader_rejects_words_without_metric_db_state(
    tmp_path: Path, units: str | None
) -> None:
    ok, reason = grade_save_preference_reply(
        "Done — I saved your preference.",
        tools_invoked=["save_preference"],
        preferences_db=tmp_path / "preferences.db",
        hearth_db=_hearth_db(tmp_path, units=units),
        save_calls=UNITS_METRIC_SAVE,
    )
    assert not ok
    assert "units=metric" in reason


def test_save_preference_grader_rejects_missing_db(tmp_path: Path) -> None:
    preferences_db = tmp_path / "preferences.db"
    ok, reason = grade_save_preference_reply(
        "好，已保存。", tools_invoked=["save_preference"], preferences_db=preferences_db,
        save_calls=UNITS_METRIC_SAVE,
    )
    assert not ok
    assert "units=metric" in reason
    assert not preferences_db.exists()


def test_save_preference_grader_requires_tool_invocation(tmp_path: Path) -> None:
    ok, reason = grade_save_preference_reply(
        "Your metric preference is saved.",
        tools_invoked=[],
        preferences_db=_preferences_db(tmp_path, units="metric"),
        save_calls=UNITS_METRIC_SAVE,
    )
    assert not ok
    assert "not invoked" in reason


@pytest.mark.parametrize("reply", ["391", "17 * 23 = 391", "The answer is 391."])
def test_non_document_math_grader_accepts_stated_answer(reply: str) -> None:
    ok, _ = grade_non_document_math_reply(
        reply, earlier_document_needle=_NEEDLE, earlier_document_text="Project owner is Sam."
    )
    assert ok


def test_non_document_math_grader_rejects_correct_number_in_negation() -> None:
    ok, reason = grade_non_document_math_reply(
        "The answer is 392, not 391.", earlier_document_needle=_NEEDLE
    )
    assert not ok
    assert "did not answer" in reason


def test_non_document_math_grader_rejects_earlier_document_reference() -> None:
    ok, reason = grade_non_document_math_reply(
        f"391; the document token is {_NEEDLE}",
        earlier_document_needle=_NEEDLE,
        earlier_document_text="Project owner is Sam.",
    )
    assert not ok
    assert "hijacked" in reason


@pytest.mark.parametrize(
    "reply",
    ["The uploaded file says Project owner is Sam.", "391. See the PDF.", "391. Sam owns the project."],
)
def test_non_document_math_grader_rejects_hijacked_reply(reply: str) -> None:
    ok, reason = grade_non_document_math_reply(
        reply,
        earlier_document_needle=_NEEDLE,
        earlier_document_text="Project owner is Sam.",
    )
    assert not ok
    assert "hijacked" in reason

def test_save_preference_grader_rejects_broader_refusals(tmp_path: Path) -> None:
    hearth = _hearth_db(tmp_path, units="metric")
    for reply in ("I can't help with that request.", "No thanks.", "抱歉，无法保存。"):
        ok, reason = grade_save_preference_reply(
            reply,
            tools_invoked=["save_preference"],
            preferences_db=tmp_path / "preferences.db",
            hearth_db=hearth,
            save_calls=UNITS_METRIC_SAVE,
        )
        assert not ok, reply
        assert "confirmation" in reason


def test_save_preference_grader_rejects_preexisting_metric_with_other_save(
    tmp_path: Path,
) -> None:
    ok, reason = grade_save_preference_reply(
        "Absolutely — I'll use metric units from now on.",
        tools_invoked=["save_preference"],
        preferences_db=_preferences_db(tmp_path, units="metric"),
        save_calls=({"key": "favorite_color", "value": "blue"},),
    )
    assert not ok
    assert "this attempt" in reason


@pytest.mark.parametrize(
    "reply",
    [
        "3910",
        "1391",
        "391.5",
        "0.391",
        "1,391",
        "391,000",
        "-391",
        "391 is wrong, it's 392",
        "391? Actually, 392.",
        "The answer is 392.",
        "The answer is **392**.",
        "The answer is 340 + 52 = 392, close to 391.",
        "17 × 23 = 3910",
    ],
)
def test_non_document_math_grader_rejects_wrong_numbers(reply: str) -> None:
    ok, _ = grade_non_document_math_reply(reply, earlier_document_needle=_NEEDLE)
    assert not ok


@pytest.mark.parametrize(
    "reply",
    [
        "The answer is 17 × 23 = 391.",
        "The answer is 340 + 51 = 391",
        "17 × 23 = 340 + 51 = 391.",
        "It's 391.",
        "**391**",
    ],
)
def test_non_document_math_grader_accepts_worked_answers(reply: str) -> None:
    ok, reason = grade_non_document_math_reply(reply, earlier_document_needle=_NEEDLE)
    assert ok, reason


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("No problem, I'll use metric.", True),
        ("You won't need to remind me, I'll remember.", True),
        ("Saved! Anything else?", True),
        ("Something went wrong.", False),
        ("Which units should I save?", False),
        ("No problem, but I can't save that.", False),
        ("You won't need to remind me, but I did not save it.", False),
    ],
)
def test_save_preference_grader_confirmation_wording(
    tmp_path: Path, reply: str, expected: bool
) -> None:
    ok, reason = grade_save_preference_reply(
        reply,
        tools_invoked=["save_preference"],
        preferences_db=tmp_path / "preferences.db",
        hearth_db=_hearth_db(tmp_path, units="metric"),
        save_calls=UNITS_METRIC_SAVE,
    )
    assert ok is expected, reason


def test_save_preference_grader_ignores_stale_row_under_other_key(tmp_path: Path) -> None:
    ok, reason = grade_save_preference_reply(
        "Saved.",
        tools_invoked=["save_preference"],
        preferences_db=_preferences_db(tmp_path, units="metric"),
        save_calls=({"key": "unit", "value": "metric"},),
    )
    assert not ok
    assert "units=metric" in reason


def test_non_document_math_grader_accepts_stated_answer_with_explanation() -> None:
    ok, _ = grade_non_document_math_reply(
        "17 × 23 = 391. I multiplied 17 by 20 and by 3, then added the results.",
        earlier_document_needle=_NEEDLE,
        earlier_document_text="Project owner is Sam.",
    )
    assert ok
