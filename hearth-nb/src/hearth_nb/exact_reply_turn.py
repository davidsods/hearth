"""Deterministic ``Reply with exactly:`` turns (HEA-167).

No third-party library: the payload is parsed with the existing turn_policy regex.
template-studio (MIT) only renders chat tokens; it does not enforce exact user echo.
"""

from __future__ import annotations

from hearth_nb.in_chat_reply import user_message_exact_reply_payload


def finalize_exact_reply_turn(user_text: str, model_reply: str) -> str:
    """Return the instructed payload verbatim; local models often break case or hyphens."""
    payload = user_message_exact_reply_payload(user_text)
    if payload is None:
        return model_reply
    return payload