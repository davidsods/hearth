"""Feature flag for read-only Mail.app inbox (HEA-58)."""

from __future__ import annotations

HEARTH_NB_MAIL_READ_ENABLED_ENV = "HEARTH_NB_MAIL_READ_ENABLED"


def nb_mail_read_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_MAIL_READ_ENABLED_ENV)