"""Telegram photo OCR (HEA-87). Default off via ``HEARTH_NB_PHOTOS_ENABLED``."""

from __future__ import annotations

import os

HEARTH_NB_PHOTOS_ENABLED_ENV = "HEARTH_NB_PHOTOS_ENABLED"


def photos_enabled() -> bool:
    raw = os.environ.get(HEARTH_NB_PHOTOS_ENABLED_ENV)
    if raw is None or not str(raw).strip():
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}