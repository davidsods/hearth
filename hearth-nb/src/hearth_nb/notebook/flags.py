"""Feature flag for nb notes + people memory (HEA-149)."""

from __future__ import annotations

HEARTH_NB_NOTES_ENABLED_ENV = "HEARTH_NB_NOTES_ENABLED"


def nb_notes_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_NOTES_ENABLED_ENV)