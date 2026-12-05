"""Per-turn trace metadata for eval and tests."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class TurnTrace:
    tools_offered: list[str] | None = None


_turn: TurnTrace | None = None


def start_turn() -> TurnTrace:
    global _turn
    _turn = TurnTrace()
    return _turn


def update_turn(*, tools_offered: list[str] | None = None) -> None:
    if _turn is not None and tools_offered is not None:
        _turn.tools_offered = list(tools_offered)


def current_turn() -> TurnTrace | None:
    return _turn