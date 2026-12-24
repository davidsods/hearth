"""Deterministic replies when stub Mail/Calendar/Reminders tools are hidden."""

from __future__ import annotations

from typing import Sequence

from hearth_nb.action_verify import ToolResultRecord, stub_capability_template
from hearth_nb.flags import nb_semantic_preference_routing_enabled


def unavailable_reply_for(
    user_text: str,
    *,
    tool_results: Sequence[ToolResultRecord] | None = None,
) -> str | None:
    """Fixed sentence for a stub capability, or None when this turn is not one."""
    return stub_capability_template(user_text, tool_results=tool_results)


def finalize_stub_capability_turn_reply(
    user_text: str,
    model_reply: str,
    *,
    tool_results: Sequence[ToolResultRecord] | None = None,
) -> str:
    """Use the fixed unavailable sentence on stub-capability turns."""
    if nb_semantic_preference_routing_enabled() and any(
        rec.name == "save_preference" and rec.status == "ok" for rec in tool_results or ()
    ):
        # Action verification combines follow-up feedback with the verified save.
        return model_reply
    det = unavailable_reply_for(user_text, tool_results=tool_results)
    if det is None:
        return model_reply
    return det
