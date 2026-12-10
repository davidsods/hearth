"""Feature flag for Google read-only connect."""

from __future__ import annotations

from hearth_nb.flags import flag_env_value

FLAG = "HEARTH_NB_GOOGLE_CONNECT_ENABLED"


def nb_google_connect_enabled() -> bool:
    return flag_env_value(FLAG)