"""Telegram photo OCR (HEA-87). Default off via ``HEARTH_NB_PHOTOS_ENABLED``."""

from __future__ import annotations

import os

HEARTH_NB_PHOTOS_ENABLED_ENV = "HEARTH_NB_PHOTOS_ENABLED"
HEARTH_NB_PHOTO_OCR_PERSIST_ENV = "HEARTH_NB_PHOTO_OCR_PERSIST"


def _env_flag(name: str) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def photos_enabled() -> bool:
    return _env_flag(HEARTH_NB_PHOTOS_ENABLED_ENV)


def photo_ocr_persist_enabled() -> bool:
    """When off (default), OCR runs in-turn only; ``thread_photos`` is not written."""
    return _env_flag(HEARTH_NB_PHOTO_OCR_PERSIST_ENV)