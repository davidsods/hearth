"""Feature flag for spreadsheet / CSV Q&A (HEA-89)."""

from __future__ import annotations

import os

HEARTH_NB_SHEETS_ENABLED_ENV = "HEARTH_NB_SHEETS_ENABLED"


def sheets_enabled_from_env() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_SHEETS_ENABLED_ENV)