"""Download helpers for inbound Telegram photos."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import NamedTuple

from hearth_nb.documents.files import make_download_dir
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.photos import photo_ocr_persist_enabled
from hearth_nb.settings import get_settings


def largest_photo_file_id(photo_sizes: object) -> str | None:
    sizes = list(photo_sizes or [])
    if not sizes:
        return None
    best = max(sizes, key=lambda item: int(getattr(item, "file_size", 0) or 0))
    file_id = getattr(best, "file_id", None)
    return str(file_id) if file_id else None


def make_photo_download_dir(data_dir: Path) -> Path:
    return make_download_dir(data_dir)


def photo_temp_cleanup(tmp_dir: Path | None) -> None:
    if tmp_dir is not None and tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)


def safe_photo_filename(file_name: str | None, *, default: str = "photo.jpg") -> str:
    from hearth_nb.documents.classify import safe_display_name

    name = safe_display_name(file_name or default)
    if not name.lower().endswith((".jpg", ".jpeg", ".png", ".heic", ".heif")):
        return f"{name}.jpg"
    return name


class PhotoCaption(NamedTuple):
    text: str
    sender_id: str


_UNAVAILABLE = "unavailable"


def store_save_photo(data_dir: Path, chat_id: str, sender_id: str, message_id: str,
                     block: str = _UNAVAILABLE) -> None:
    from hearth_nb.document_memory import document_memory_store
    from hearth_nb.photos.save import photo_save_key

    document_memory_store(data_dir).upsert_thread_photo(
        photo_save_key(chat_id, sender_id), telegram_message_id=message_id, image_block=block,
        ordered=True, replace_block=_UNAVAILABLE if block != _UNAVAILABLE else None,
    )


def caption_from_message(message: object) -> str | PhotoCaption:
    from hearth_nb.photos.save import photo_save_enabled

    text = sanitize_document_text(str(getattr(message, "caption", None) or "").strip())
    if not (photo_save_enabled() and photo_ocr_persist_enabled()) or getattr(message, "sender_chat", None) is not None:
        return text
    sender = getattr(message, "from_user", None)
    sender_id = getattr(sender, "id", None)
    if type(sender_id) is int and sender_id > 0 and not getattr(sender, "is_bot", False):
        chat_id = getattr(message, "chat_id", None) or getattr(getattr(message, "chat", None), "id", None)
        message_id = getattr(message, "message_id", None)
        if chat_id is not None and message_id is not None:
            # Both Telegram image paths extract the caption before size checks or downloads.
            store_save_photo(get_settings().data_dir, str(chat_id), str(sender_id), str(message_id))
        return PhotoCaption(text, str(sender_id))
    return text
