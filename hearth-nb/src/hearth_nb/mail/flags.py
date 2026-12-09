"""Feature flag for read-only Mail.app inbox (HEA-58)."""

from __future__ import annotations

HEARTH_NB_MAIL_READ_ENABLED_ENV = "HEARTH_NB_MAIL_READ_ENABLED"


def nb_mail_read_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_MAIL_READ_ENABLED_ENV)


def nb_mail_draft_enabled() -> bool:
    """HEA-99: save reply drafts into Mail.app (never transmits)."""
    from hearth_nb.flags import flag_env_value

    return flag_env_value("HEARTH_NB_MAIL_DRAFT_ENABLED")