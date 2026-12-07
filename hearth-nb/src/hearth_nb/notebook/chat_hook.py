"""Early notebook turn in ``chat()`` (deterministic, no model)."""

from __future__ import annotations

from hearth_nb.notebook.flags import nb_notes_enabled
from hearth_nb.notebook.runtime import notebook_backend_from_env
from hearth_nb.notebook.turn import try_handle_notebook_turn


def try_notebook_early_reply(
    user_text: str,
    *,
    data_dir,
    chat_id: str,
    source_message_id: str | None,
) -> str | None:
    if not nb_notes_enabled():
        return None
    sid: int | None = None
    if source_message_id is not None:
        try:
            sid = int(str(source_message_id))
        except ValueError:
            sid = None
    backend = notebook_backend_from_env(data_dir)
    out = try_handle_notebook_turn(
        backend,
        chat_id=chat_id,
        user_text=user_text,
        source_message_id=sid,
    )
    if out is None or not out.skip_agent:
        return None
    return out.reply