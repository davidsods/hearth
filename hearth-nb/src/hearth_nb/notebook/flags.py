"""Feature flag for nb notes + people memory (HEA-149)."""

from __future__ import annotations

import os

HEARTH_NB_NOTES_ENABLED_ENV = "HEARTH_NB_NOTES_ENABLED"

_OFF = frozenset({"0", "false", "no", "off"})


def nb_notes_enabled() -> bool:
    raw = os.environ.get(HEARTH_NB_NOTES_ENABLED_ENV)
    if raw is None or not str(raw).strip():
        return False
    return str(raw).strip().lower() not in _OFF