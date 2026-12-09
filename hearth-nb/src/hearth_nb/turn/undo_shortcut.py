"""Undo shortcut before registry build (main ``chat()`` order)."""

from __future__ import annotations

from typing import Any

from hearth_nb.reply_sanitize import sanitize_assistant_reply
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.reminders.runtime import set_reminder_turn_context
def complete_undo_immediate_reply(
    user_text: str,
    *,
    settings: Any,
    history: Any,
    chat_id: str,
    source_message_id: str | None,
) -> str | None:
    """Finalize and remember undo when enabled; otherwise ``None``."""
    from hearth_nb.undo_turn import try_undo_turn_reply

    undo_reply = try_undo_turn_reply(
        user_text,
        chat_id=chat_id,
        source_message_id=source_message_id,
        data_dir=getattr(settings, "data_dir", None),
    )
    if undo_reply is None:
        return None
    # Deterministic journal text: skip claim verification (it has no tool results
    # and would rewrite "Undid: removed saved preference ..." to "nothing changed").
    finalized = redact_secrets(sanitize_assistant_reply(undo_reply))
    set_reminder_turn_context(None)
    if history is not None:
        from hearth_nb.app import _remember_turn

        _remember_turn(history, user_text, finalized)
    return finalized