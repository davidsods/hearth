"""Deterministic undo turns (HEA-104), gated by ``HEARTH_NB_UNDO_ENABLED``."""

from __future__ import annotations

import re
from pathlib import Path

from hearth_nb.action_journal import undo_enabled
from hearth_nb.file_organize_config import file_organize_undo_enabled
from hearth_nb.reminders.runtime import get_reminder_turn_context
from hearth_nb.send_turn import in_media_caption_turn
from hearth_nb.undo_writes import undo_with_writes

_UNDO_EXACT = re.compile(r"^\s*undo\s*\.?\s*$", re.IGNORECASE)
_UNDO_THAT = re.compile(r"^\s*undo\s+that\s*\.?\s*$", re.IGNORECASE)
_UNDO_NEVER_MIND = re.compile(
    r"^\s*never\s+mind,?\s+undo\s+it\s*\.?\s*$",
    re.IGNORECASE,
)


def user_message_requests_undo(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    return bool(
        _UNDO_EXACT.match(stripped)
        or _UNDO_THAT.match(stripped)
        or _UNDO_NEVER_MIND.match(stripped)
    )


def undo_turn_enabled() -> bool:
    return undo_enabled() or file_organize_undo_enabled()


def try_undo_turn_reply(
    user_text: str,
    *,
    chat_id: str,
    source_message_id: str | None = None,
    data_dir: Path | None = None,
) -> str | None:
    if in_media_caption_turn() or not undo_turn_enabled() or not user_message_requests_undo(user_text):
        return None
    ctx = get_reminder_turn_context()
    cid = chat_id or (ctx.chat_id if ctx else "hearth-nb")
    sid = source_message_id or (ctx.source_message_id if ctx else None)
    return undo_with_writes(chat_id=cid, source_message_id=sid, data_dir=data_dir)
