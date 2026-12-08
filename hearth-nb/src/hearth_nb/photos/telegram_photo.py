"""Download helpers for inbound Telegram photos."""

from __future__ import annotations

import shutil
from pathlib import Path

from hearth_nb.documents.files import make_download_dir
from hearth_nb.documents.sanitize import sanitize_document_text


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


def caption_from_message(message: object) -> str:
    return sanitize_document_text(str(getattr(message, "caption", None) or "").strip())