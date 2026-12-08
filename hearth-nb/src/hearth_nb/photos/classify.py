"""Image filename and MIME allowlist for Telegram photos and image documents."""

from __future__ import annotations

from pathlib import Path

IMAGE_EXTENSIONS = {
    ".jpg": "image",
    ".jpeg": "image",
    ".png": "image",
    ".heic": "image",
    ".heif": "image",
}

IMAGE_MIME_TYPES = {
    "image/jpeg": "image",
    "image/png": "image",
    "image/heic": "image",
    "image/heif": "image",
}


def classify_image(filename: str, mime_type: str | None) -> str | None:
    suffix = Path(filename or "").suffix.lower()
    if suffix:
        return IMAGE_EXTENSIONS.get(suffix)
    mime = (mime_type or "").split(";", 1)[0].strip().lower()
    if not mime:
        return None
    return IMAGE_MIME_TYPES.get(mime)


def is_image_document(filename: str, mime_type: str | None) -> bool:
    return classify_image(filename, mime_type) is not None