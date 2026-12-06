"""HEA-203: preference save-and-recall at production defaults (red on base when default off)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.acceptance.suite import AcceptanceSession, load_handlers
from hearth_nb.preference_turn import preference_turn_enabled


def test_preference_turn_default_on_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", raising=False)
    assert preference_turn_enabled() is True
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "0")
    assert preference_turn_enabled() is False


def test_preference_save_recall_through_production_defaults(tmp_path: Path) -> None:
    """Hermetic Telegram path with no feature-flag env overrides (CI gate for HEA-203)."""

    preference_save_recall = load_handlers()["preference_save_recall"]

    async def _run() -> None:
        session = AcceptanceSession(
            tmp_path,
            flag=None,
            flag_on=False,
            model="llama3.2",
            real=False,
        )
        try:
            await preference_save_recall(session)
        finally:
            session.close()

    asyncio.run(_run())