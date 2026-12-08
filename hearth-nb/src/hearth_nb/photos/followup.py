"""Inject latest stored photo OCR when the user asks about the current photo."""

from __future__ import annotations

import re

from hearth_nb.document_memory import DocumentMemoryStore, StoredPhoto
from hearth_nb.photos import photo_ocr_persist_enabled, photos_enabled

_PHOTO_CUE = re.compile(
    r"\b(?:this|that|the|latest)\s+photo\b"
    r"|\b(?:in|on|from)\s+(?:this|that|the)\s+(?:image|picture|pic)\b"
    r"|\bwhat\s+does\s+(?:this|that|the)\s+(?:photo|image|picture)\s+(?:say|show)\b",
    re.IGNORECASE,
)


def user_message_needs_photo_context(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped or not photos_enabled():
        return False
    if _PHOTO_CUE.search(stripped):
        return True
    lowered = stripped.lower()
    if "this photo" in lowered or "that photo" in lowered:
        return True
    return False


def prepare_photo_context_message(
    memory: DocumentMemoryStore,
    chat_id: str,
    user_text: str,
) -> str | None:
    if not user_message_needs_photo_context(user_text):
        return None
    if not photo_ocr_persist_enabled():
        return None
    stored = memory.get_thread_photo(chat_id)
    if stored is None:
        return None
    return stored.image_block


def latest_stored_photo(memory: DocumentMemoryStore, chat_id: str) -> StoredPhoto | None:
    return memory.get_thread_photo(chat_id)