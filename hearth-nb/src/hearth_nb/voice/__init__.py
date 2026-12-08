"""Telegram voice notes (HEA-57)."""

from __future__ import annotations

import os

HEARTH_NB_VOICE_ENABLED_ENV = "HEARTH_NB_VOICE_ENABLED"


def voice_notes_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_VOICE_ENABLED_ENV)