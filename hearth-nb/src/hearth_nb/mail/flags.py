"""Feature flag for read-only Mail.app inbox (HEA-58)."""

from __future__ import annotations

import os

HEARTH_NB_MAIL_READ_ENABLED_ENV = "HEARTH_NB_MAIL_READ_ENABLED"


def nb_mail_read_enabled() -> bool:
    v = (os.environ.get(HEARTH_NB_MAIL_READ_ENABLED_ENV) or "").strip().lower()
    return v in {"1", "true", "yes", "on"}