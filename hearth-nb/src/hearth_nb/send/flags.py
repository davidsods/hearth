"""Feature flag and allow-list for HEA-53 outbound send."""

from __future__ import annotations

import os

HEARTH_NB_SEND_ENABLED_ENV = "HEARTH_NB_SEND_ENABLED"
HEARTH_NB_SEND_ALLOWED_RECIPIENTS_ENV = "HEARTH_NB_SEND_ALLOWED_RECIPIENTS"
HEARTH_NB_SEND_BACKEND_ENV = "HEARTH_NB_SEND_BACKEND"


def nb_send_enabled() -> bool:
    raw = (os.environ.get(HEARTH_NB_SEND_ENABLED_ENV) or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def send_allowed_recipients() -> frozenset[str] | None:
    """When set, only these recipient strings (lowercased) may be sent to."""
    raw = (os.environ.get(HEARTH_NB_SEND_ALLOWED_RECIPIENTS_ENV) or "").strip()
    if not raw:
        return None
    parts = [p.strip().lower() for p in raw.split(",") if p.strip()]
    return frozenset(parts) if parts else None


def send_backend_name() -> str:
    return (os.environ.get(HEARTH_NB_SEND_BACKEND_ENV) or "recording").strip().lower()