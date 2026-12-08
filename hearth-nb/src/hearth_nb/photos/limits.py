"""Size caps and fixed user-facing replies for inbound photos."""

from __future__ import annotations

import os

MAX_PHOTO_BYTES_DEFAULT = 10 * 1024 * 1024
MAX_OCR_TEXT_CHARS_DEFAULT = 24_000

NO_TEXT_REPLY = "I can't read any text in this image."
OCR_SETUP_REPLY = (
    "Photo text needs local OCR on this Mac. Install hearth-nb with the macos extra "
    "(ocrmac over Apple Vision), set HEARTH_NB_PHOTOS_ENABLED=1, and restart the bot."
)
OCR_FAILED_REPLY = "I could not read text from that image. Try a clearer photo or type your question."
PHOTO_OVERSIZE_REPLY = (
    "That image is too large (max 10 MB). Send a smaller photo or type your question."
)
PHOTO_DOWNLOAD_ERROR_REPLY = "I could not download that image. Please try again."

__all__ = [
    "MAX_PHOTO_BYTES_DEFAULT",
    "MAX_OCR_TEXT_CHARS_DEFAULT",
    "NO_TEXT_REPLY",
    "OCR_SETUP_REPLY",
    "OCR_FAILED_REPLY",
    "PHOTO_OVERSIZE_REPLY",
    "PHOTO_DOWNLOAD_ERROR_REPLY",
    "max_photo_bytes",
    "max_ocr_text_chars",
    "oversize_photo_reply",
]


def max_photo_bytes() -> int:
    raw = os.environ.get("HEARTH_NB_PHOTO_MAX_BYTES")
    if raw is None or not str(raw).strip():
        return MAX_PHOTO_BYTES_DEFAULT
    value = int(str(raw).strip())
    if value < 1:
        raise ValueError("HEARTH_NB_PHOTO_MAX_BYTES must be >= 1")
    return value


def max_ocr_text_chars() -> int:
    raw = os.environ.get("HEARTH_NB_PHOTO_MAX_OCR_CHARS")
    if raw is None or not str(raw).strip():
        return MAX_OCR_TEXT_CHARS_DEFAULT
    value = int(str(raw).strip())
    if value < 1:
        raise ValueError("HEARTH_NB_PHOTO_MAX_OCR_CHARS must be >= 1")
    return value


def oversize_photo_reply(max_bytes: int | None = None) -> str:
    limit_mb = (max_bytes if max_bytes is not None else max_photo_bytes()) / (1024 * 1024)
    if abs(limit_mb - 10.0) < 0.01:
        return PHOTO_OVERSIZE_REPLY
    return (
        f"That image is too large (max {limit_mb:.0f} MB). "
        "Send a smaller photo or type your question."
    )