"""Telegram voice notes (HEA-57)."""

from __future__ import annotations

import os

HEARTH_NB_VOICE_ENABLED_ENV = "HEARTH_NB_VOICE_ENABLED"


def voice_notes_enabled() -> bool:
    raw = os.environ.get(HEARTH_NB_VOICE_ENABLED_ENV)
    if raw is None or not str(raw).strip():
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}