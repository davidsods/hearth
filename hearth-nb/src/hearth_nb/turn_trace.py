"""Per-turn trace metadata for eval and tests."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class TurnTrace:
    tools_offered: list[str] | None = None
    tools_invoked: list[str] | None = None
    tool_profile: str | None = None
    turn_intent: str | None = None


_turn: TurnTrace | None = None


def start_turn() -> TurnTrace:
    global _turn
    _turn = TurnTrace()
    return _turn


def update_turn(
    *,
    tools_offered: list[str] | None = None,
    tools_invoked: list[str] | None = None,
    tool_profile: str | None = None,
    turn_intent: str | None = None,
) -> None:
    if _turn is None:
        return
    if tools_offered is not None:
        _turn.tools_offered = list(tools_offered)
    if tools_invoked is not None:
        _turn.tools_invoked = list(tools_invoked)
    if tool_profile is not None:
        _turn.tool_profile = tool_profile
    if turn_intent is not None:
        _turn.turn_intent = turn_intent


def current_turn() -> TurnTrace | None:
    return _turn