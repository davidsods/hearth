"""Feature flag for hearth-nb browser tools (HEA-227)."""

from __future__ import annotations

import os

HEARTH_NB_BROWSER_ENABLED_ENV = "HEARTH_NB_BROWSER_ENABLED"
HEARTH_NB_BROWSER_ACTIONS_ENABLED_ENV = "HEARTH_NB_BROWSER_ACTIONS_ENABLED"

_OFF = "Browser tools are disabled (HEARTH_NB_BROWSER_ENABLED=false)."


def nb_browser_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_BROWSER_ENABLED_ENV)


def nb_browser_actions_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return nb_browser_enabled() and flag_env_value(HEARTH_NB_BROWSER_ACTIONS_ENABLED_ENV)


def browser_disabled_message() -> str:
    return _OFF
