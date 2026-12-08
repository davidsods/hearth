"""HEA-199: add_reminder must not surface internal ids or require user-provided anchors."""

from __future__ import annotations

from pathlib import Path

import pytest

from hearth_nb.reminders.runtime import (
    reset_reminder_service_for_tests,
    set_reminder_turn_context,
)
from hearth_nb.tools.reminders import reminder_tools

_DUE = "2026-12-07T17:00:00+00:00"


@pytest.fixture(autouse=True)
def _reset_reminders() -> None:
    reset_reminder_service_for_tests()
    yield
    reset_reminder_service_for_tests()


@pytest.mark.asyncio
async def test_add_reminder_without_turn_context_sets_pending_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    set_reminder_turn_context(None)

    add = next(tool for tool in reminder_tools() if tool.name == "add_reminder")
    body = str(
        await add.execute(
            title="call the dentist",
            due_iso=_DUE,
            _hearth_chat_id="chat-199",
            _hearth_user_turn_text="Remind me at 5 to call the dentist",
        )
    )
    assert "source message id" not in body.lower()
    assert not body.startswith("TOOL_ERROR")
    assert body.lower().startswith("reminder set")

    db = tmp_path / "data" / "nb" / "reminders.db"
    assert db.is_file()
    import sqlite3

    rows = sqlite3.connect(db).execute(
        "SELECT status, text FROM reminders WHERE chat_id=? AND status='pending'",
        ("chat-199",),
    ).fetchall()
    assert rows and "dentist" in rows[0][1]


def test_reminders_default_off_when_flag_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb.reminders.runtime import nb_reminders_enabled

    monkeypatch.delenv("HEARTH_NB_REMINDERS_ENABLED", raising=False)
    assert nb_reminders_enabled() is False


def test_stub_refusal_expected_when_reminders_default_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hearth_nb.test_quality.stub_flags import stub_refusal_expected

    monkeypatch.delenv("HEARTH_NB_REMINDERS_ENABLED", raising=False)
    assert stub_refusal_expected("reminder") is True