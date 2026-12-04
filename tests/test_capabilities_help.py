"""HEA-71 deterministic capability inventory and routing."""

from __future__ import annotations

from hearth_daemon.capabilities_help import (
    build_capabilities_help_reply,
    user_message_requests_capabilities_help,
)
from hearth_daemon.intent_router import TurnIntent, classify_turn_intent
from hearth_daemon.tools.catalog import HEARTH_TOOL_CATALOG
from hearth_daemon.tools.catalog import ToolCatalogEntry


def test_capabilities_help_intent_classification() -> None:
    assert classify_turn_intent("What can you do?") == TurnIntent.CAPABILITIES_HELP
    assert classify_turn_intent("help") == TurnIntent.CAPABILITIES_HELP
    assert classify_turn_intent("How can you help me?") == TurnIntent.CAPABILITIES_HELP
    assert not user_message_requests_capabilities_help("Help me find my tax PDF")
    assert classify_turn_intent("Help me find my tax PDF") != TurnIntent.CAPABILITIES_HELP


def test_capabilities_reply_lists_real_and_unavailable_from_catalog() -> None:
    reply = build_capabilities_help_reply(web_research_enabled=True)
    real_count = sum(1 for e in HEARTH_TOOL_CATALOG if e.status == "real")
    assert real_count >= 1
    assert "Remember" in reply or "remember" in reply.lower()
    assert "Not yet" in reply
    assert "Email" in reply
    assert "Reminders" in reply
    with_flag = build_capabilities_help_reply(
        web_research_enabled=True,
        reminders_enabled=True,
    ).lower()
    assert "remind" in with_flag


def test_capabilities_reply_omits_web_when_disabled() -> None:
    with_web = build_capabilities_help_reply(web_research_enabled=True).lower()
    without_web = build_capabilities_help_reply(web_research_enabled=False).lower()
    assert "web" in with_web
    assert "web" not in without_web


def test_capabilities_reply_tracks_catalog_change(monkeypatch) -> None:
    import hearth_daemon.capabilities_help as cap_mod

    fake = (
        ToolCatalogEntry("save_preference", "real", "prefs"),
        ToolCatalogEntry("search_local_files", "real", "files"),
    )
    monkeypatch.setattr(cap_mod, "HEARTH_TOOL_CATALOG", fake)
    reply = build_capabilities_help_reply(web_research_enabled=False)
    assert "remember" in reply.lower()
    assert "file" in reply.lower()
    assert "web" not in reply.lower()
    assert "skill" not in reply.lower()