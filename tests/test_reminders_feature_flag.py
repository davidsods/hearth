"""HEA-48 default-off flag (HEARTH_REMINDERS_ENABLED)."""

from __future__ import annotations

from hearth_daemon.agent import build_agent
from hearth_daemon.config import Settings
from hearth_daemon.intent_router import TurnIntent, classify_turn_intent
from hearth_daemon.model_observability import registered_function_tool_names
from hearth_daemon.tool_prepare import offered_tools_for_user_turn
from hearth_daemon.tools.catalog import REMINDER_TOOL_NAMES, tool_name_offered_to_model


def test_catalog_hides_reminder_tools_when_flag_off() -> None:
    for name in REMINDER_TOOL_NAMES:
        assert not tool_name_offered_to_model(name, reminders_enabled=False)
        assert tool_name_offered_to_model(name, reminders_enabled=True)


def test_flag_on_enables_routing_and_tools() -> None:
    settings = Settings(reminders_enabled=True)
    assert settings.reminders_enabled is True
    assert (
        classify_turn_intent("What reminders do I have?", reminders_enabled=True)
        == TurnIntent.REMINDER
    )
    agent = build_agent(settings)
    names = registered_function_tool_names(agent)
    offered = offered_tools_for_user_turn(
        "Remind me tomorrow at 9 to stretch",
        names,
        reminders_enabled=True,
    )
    assert "add_reminder" in offered


def test_flag_off_matches_main_stub_routing() -> None:
    settings = Settings()
    assert not settings.reminders_enabled
    assert (
        classify_turn_intent("Remind me at 5 to call mom", reminders_enabled=False)
        == TurnIntent.STUB_CAPABILITY
    )
    agent = build_agent(settings)
    names = registered_function_tool_names(agent)
    offered = offered_tools_for_user_turn(
        "Remind me at 5 to call mom",
        names,
        reminders_enabled=False,
    )
    assert not offered