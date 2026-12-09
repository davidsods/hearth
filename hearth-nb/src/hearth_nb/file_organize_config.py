"""Feature flag helpers for file organize (HEA-91)."""

from __future__ import annotations

HEARTH_NB_FILE_ORGANIZE_ENABLED_ENV = "HEARTH_NB_FILE_ORGANIZE_ENABLED"


def nb_file_organize_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_FILE_ORGANIZE_ENABLED_ENV)


def file_organize_undo_enabled() -> bool:
    return nb_file_organize_enabled()