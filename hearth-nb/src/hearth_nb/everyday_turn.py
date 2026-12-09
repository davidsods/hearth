"""Deterministic everyday replies before the nanobot loop (HEA-144)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from hearth_nb import tracing
from hearth_nb.everyday import EVERYDAY_PATH_MARKER
from hearth_nb.everyday_runtime import try_resolve_everyday
from hearth_nb.intent_router import TurnIntent
from hearth_nb.tracing_hook import TracingHook


@dataclass
class EverydayTurnSetup:
    early_reply: str | None = None


def apply_everyday_turn_before_agent(
    user_text: str,
    *,
    data_dir: Path,
    tracing_hook: TracingHook,
) -> EverydayTurnSetup:
    result = try_resolve_everyday(user_text, data_dir=data_dir)
    if result is None:
        return EverydayTurnSetup()
    tracing.update_turn(intent=TurnIntent.EVERYDAY.value)
    if result.number_only:
        tracing.update_turn(tool_profile="none")
        tracing.trace_event("everyday_number_only")
    else:
        # Keep the established path marker for the ordinary everyday replies.
        tracing_hook.record_deterministic_tool(EVERYDAY_PATH_MARKER, result=result.reply)
    return EverydayTurnSetup(early_reply=result.reply)
