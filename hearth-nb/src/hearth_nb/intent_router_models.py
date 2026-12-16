"""Pydantic schema for Ollama JSON intent routing (HEA-47)."""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field

from hearth_nb.intent_router import TurnIntent


class RoutedIntentLabel(str, Enum):
    """JSON-safe intent labels exposed to the router model."""

    CHITCHAT_NO_TOOLS = "chitchat_no_tools"
    QUESTION_NO_TOOLS = "question_no_tools"
    WEB_RESEARCH = "web_research"
    FILE_LOCAL = "file_local"
    SKILL = "skill"
    PREFERENCE_SAVE = "preference_save"
    PREFERENCE_INCOMPLETE = "preference_incomplete"
    PREFERENCE_LIST = "preference_list"
    STUB_CAPABILITY = "stub_capability"
    CALENDAR_WRITE = "calendar_write"


_ROUTED_TO_TURN: dict[RoutedIntentLabel, TurnIntent] = {
    RoutedIntentLabel.CHITCHAT_NO_TOOLS: TurnIntent.CHITCHAT_NO_TOOLS,
    RoutedIntentLabel.QUESTION_NO_TOOLS: TurnIntent.QUESTION_NO_TOOLS,
    RoutedIntentLabel.WEB_RESEARCH: TurnIntent.WEB_RESEARCH,
    RoutedIntentLabel.FILE_LOCAL: TurnIntent.FILE_LOCAL,
    RoutedIntentLabel.SKILL: TurnIntent.SKILL,
    RoutedIntentLabel.PREFERENCE_SAVE: TurnIntent.PREFERENCE_SAVE,
    RoutedIntentLabel.PREFERENCE_INCOMPLETE: TurnIntent.PREFERENCE_INCOMPLETE,
    RoutedIntentLabel.PREFERENCE_LIST: TurnIntent.PREFERENCE_LIST,
    RoutedIntentLabel.STUB_CAPABILITY: TurnIntent.STUB_CAPABILITY,
}


class IntentRouterOutput(BaseModel):
    """Constrained router output validated before applying tool profile."""

    intent: RoutedIntentLabel
    confidence: float = Field(ge=0.0, le=1.0, default=0.5)


def turn_intent_from_router(output: IntentRouterOutput) -> TurnIntent:
    if output.intent == RoutedIntentLabel.CALENDAR_WRITE:
        # HEA-97: calendar writes are real only behind the write flag; otherwise
        # they stay the honest "not available yet" stub, as before.
        from hearth_nb.calendar_write import nb_calendar_write_enabled

        if nb_calendar_write_enabled():
            return TurnIntent.CALENDAR_WRITE
        return TurnIntent.STUB_CAPABILITY
    return _ROUTED_TO_TURN[output.intent]


def intent_router_json_schema() -> dict:
    return IntentRouterOutput.model_json_schema()