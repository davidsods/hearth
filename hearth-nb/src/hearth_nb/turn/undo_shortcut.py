"""Undo shortcut before registry build (main ``chat()`` order)."""

from __future__ import annotations

from typing import Any

from hearth_nb.document_memory import hearth_db_store
from hearth_nb.finalize_reply import finalize_turn_reply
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
        user_text, chat_id=chat_id, source_message_id=source_message_id
    )
    if undo_reply is None:
        return None
    finalized = finalize_turn_reply(
        user_text,
        undo_reply,
        tool_results=[],
        memory=hearth_db_store(settings.data_dir),
    )
    set_reminder_turn_context(None)
    if history is not None:
        from hearth_nb.app import _remember_turn

        _remember_turn(history, user_text, finalized)
    return finalized