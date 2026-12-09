"""Feature flag helpers for file organize (HEA-91)."""

from __future__ import annotations

HEARTH_NB_ORGANIZE_FILES_ENABLED_ENV = "HEARTH_NB_ORGANIZE_FILES_ENABLED"

_ORGANIZE_APPROVAL_TTL_SECONDS = 300


def organize_files_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_ORGANIZE_FILES_ENABLED_ENV)


def nb_file_organize_enabled() -> bool:
    """Alias for older call sites."""
    return organize_files_enabled()


def file_organize_undo_enabled() -> bool:
    return organize_files_enabled()


def organize_approval_ttl_seconds() -> int:
    return _ORGANIZE_APPROVAL_TTL_SECONDS