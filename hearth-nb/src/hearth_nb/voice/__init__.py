"""Telegram voice notes (HEA-57)."""

from __future__ import annotations

HEARTH_NB_VOICE_ENABLED_ENV = "HEARTH_NB_VOICE_ENABLED"
VOICE_ACTIONS_FLAG = "HEARTH_NB_TELEGRAM_VOICE_ACTIONS_ENABLED"


def voice_actions_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(VOICE_ACTIONS_FLAG)


def voice_notes_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_VOICE_ENABLED_ENV)
