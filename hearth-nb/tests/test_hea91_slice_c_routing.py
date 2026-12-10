"""HEA-91 slice C: routing when organize flag is on."""

from __future__ import annotations

import pytest

from hearth_nb.file_organize import user_message_requests_file_organize
from hearth_nb.intent_router import TurnIntent, classify_turn_intent
from hearth_nb.tool_prepare import offered_tools_for_user_turn
from hearth_nb.tools.pool import build_hearth_tool_pool
from hearth_nb.tools.file_search_sanitize import sanitize_search_term


def test_organize_clue_without_flag_stays_generic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_ORGANIZE_FILES_ENABLED", raising=False)
    assert user_message_requests_file_organize("clean up my Downloads")
    assert classify_turn_intent("clean up my Downloads") != TurnIntent.FILE_LOCAL


def test_organize_routing_with_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_ORGANIZE_FILES_ENABLED", "1")
    assert classify_turn_intent("clean up my Downloads") == TurnIntent.FILE_LOCAL
    names = [tool.name for tool in build_hearth_tool_pool()]
    assert "apply_file_organize_plan" in offered_tools_for_user_turn("clean up my Downloads", names)


def test_sanitize_strips_bidi() -> None:
    assert sanitize_search_term("tax\u202ainvoice") == "taxinvoice"