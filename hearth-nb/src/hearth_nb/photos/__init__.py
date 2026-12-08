"""Telegram photo OCR (HEA-87). Default off via ``HEARTH_NB_PHOTOS_ENABLED``."""

from __future__ import annotations

HEARTH_NB_PHOTOS_ENABLED_ENV = "HEARTH_NB_PHOTOS_ENABLED"
HEARTH_NB_PHOTO_OCR_PERSIST_ENV = "HEARTH_NB_PHOTO_OCR_PERSIST"


def photos_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_PHOTOS_ENABLED_ENV)


def photo_ocr_persist_enabled() -> bool:
    """When off (default), OCR runs in-turn only; ``thread_photos`` is not written."""
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_PHOTO_OCR_PERSIST_ENV)