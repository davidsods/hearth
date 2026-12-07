"""Feature flag for spreadsheet / CSV Q&A (HEA-89)."""

from __future__ import annotations

import os

HEARTH_NB_SHEETS_ENABLED_ENV = "HEARTH_NB_SHEETS_ENABLED"


def sheets_enabled_from_env() -> bool:
    raw = os.environ.get(HEARTH_NB_SHEETS_ENABLED_ENV)
    if raw is None or not str(raw).strip():
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}