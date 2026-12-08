"""Size caps and fixed user-facing replies for inbound photos."""

from __future__ import annotations

import os

MAX_PHOTO_BYTES_DEFAULT = 10 * 1024 * 1024
MAX_OCR_TEXT_CHARS_DEFAULT = 24_000
MAX_PHOTO_WIDTH_DEFAULT = 4096
MAX_PHOTO_HEIGHT_DEFAULT = 4096
MAX_PHOTO_MEGAPIXELS_DEFAULT = 16

NO_TEXT_REPLY = "I can't read any text in this image."
PHOTO_DIMENSIONS_REPLY = (
    "That image is too large to process. Send a smaller photo or type your question."
)
PHOTO_UNSUPPORTED_IMAGE_REPLY = (
    "I could not read that image format. Send a JPG or PNG photo, or type your question."
)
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
    "PHOTO_DIMENSIONS_REPLY",
    "PHOTO_UNSUPPORTED_IMAGE_REPLY",
    "MAX_PHOTO_WIDTH_DEFAULT",
    "MAX_PHOTO_HEIGHT_DEFAULT",
    "MAX_PHOTO_MEGAPIXELS_DEFAULT",
    "max_photo_bytes",
    "max_ocr_text_chars",
    "max_photo_width",
    "max_photo_height",
    "max_photo_megapixels",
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


def max_photo_width() -> int:
    raw = os.environ.get("HEARTH_NB_PHOTO_MAX_WIDTH")
    if raw is None or not str(raw).strip():
        return MAX_PHOTO_WIDTH_DEFAULT
    value = int(str(raw).strip())
    if value < 1:
        raise ValueError("HEARTH_NB_PHOTO_MAX_WIDTH must be >= 1")
    return value


def max_photo_height() -> int:
    raw = os.environ.get("HEARTH_NB_PHOTO_MAX_HEIGHT")
    if raw is None or not str(raw).strip():
        return MAX_PHOTO_HEIGHT_DEFAULT
    value = int(str(raw).strip())
    if value < 1:
        raise ValueError("HEARTH_NB_PHOTO_MAX_HEIGHT must be >= 1")
    return value


def max_photo_megapixels() -> int:
    raw = os.environ.get("HEARTH_NB_PHOTO_MAX_MEGAPIXELS")
    if raw is None or not str(raw).strip():
        return MAX_PHOTO_MEGAPIXELS_DEFAULT
    value = int(str(raw).strip())
    if value < 1:
        raise ValueError("HEARTH_NB_PHOTO_MAX_MEGAPIXELS must be >= 1")
    return value


def oversize_photo_reply(max_bytes: int | None = None) -> str:
    limit_mb = (max_bytes if max_bytes is not None else max_photo_bytes()) / (1024 * 1024)
    if abs(limit_mb - 10.0) < 0.01:
        return PHOTO_OVERSIZE_REPLY
    return (
        f"That image is too large (max {limit_mb:.0f} MB). "
        "Send a smaller photo or type your question."
    )