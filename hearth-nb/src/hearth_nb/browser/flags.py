"""Feature flag for hearth-nb browser tools (HEA-227)."""

from __future__ import annotations

import os

HEARTH_NB_BROWSER_ENABLED_ENV = "HEARTH_NB_BROWSER_ENABLED"

_OFF = "Browser tools are disabled (HEARTH_NB_BROWSER_ENABLED=false)."


def nb_browser_enabled() -> bool:
    from hearth_nb import flags

    return flags.nb_browser_enabled()


def browser_disabled_message() -> str:
    return _OFF


def nb_browser_tabs_enabled() -> bool:
    from hearth_nb import flags

    return flags.nb_browser_tabs_enabled()
