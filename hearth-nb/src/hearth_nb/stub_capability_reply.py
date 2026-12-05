"""Deterministic replies when stub Mail/Calendar/Reminders tools are hidden."""

from __future__ import annotations

from hearth_nb.action_verify import stub_capability_template


def unavailable_reply_for(user_text: str) -> str | None:
    """Fixed sentence for a stub capability, or None when this turn is not one."""
    return stub_capability_template(user_text)


def finalize_stub_capability_turn_reply(user_text: str, model_reply: str) -> str:
    """Use the fixed unavailable sentence on stub-capability turns."""
    det = unavailable_reply_for(user_text)
    if det is None:
        return model_reply
    return det