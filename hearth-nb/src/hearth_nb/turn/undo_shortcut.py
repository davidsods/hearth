"""Undo shortcut before registry build (main ``chat()`` order)."""

from __future__ import annotations

from typing import Any

from hearth_nb.reminders.runtime import set_reminder_turn_context
from hearth_nb.reply_prompt_guard import block_system_prompt_leak_reply
from hearth_nb.reply_sanitize import sanitize_assistant_reply
from hearth_nb.secret_redaction import redact_secrets


def complete_undo_immediate_reply(
    user_text: str,
    *,
    history: Any,
    chat_id: str,
    source_message_id: str | None,
) -> str | None:
    """Finalize and remember undo when enabled; otherwise ``None``."""
    from hearth_nb.undo_turn import try_undo_turn_reply

    undo_reply = try_undo_turn_reply(
        user_text, chat_id=chat_id, source_message_id=source_message_id
    )
    if undo_reply is None:
        return None
    # The journal reports the outcome after applying the inverse. It has no model
    # tool results for the model reply verifier to use as evidence.
    sanitized = redact_secrets(sanitize_assistant_reply(undo_reply))
    finalized = block_system_prompt_leak_reply(sanitized)
    set_reminder_turn_context(None)
    if history is not None:
        from hearth_nb.app import _remember_turn

        _remember_turn(history, user_text, finalized)
    return finalized