"""Feature flag for hearth-nb browser tools (HEA-227)."""

from __future__ import annotations

import os

HEARTH_NB_BROWSER_ENABLED_ENV = "HEARTH_NB_BROWSER_ENABLED"

_OFF = "Browser tools are disabled (HEARTH_NB_BROWSER_ENABLED=false)."


def nb_browser_enabled() -> bool:
    raw = (os.environ.get(HEARTH_NB_BROWSER_ENABLED_ENV) or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def browser_disabled_message() -> str:
    return _OFF