from hearth_nb.flags import flag_env_value


def nb_permission_check_enabled() -> bool:
    return flag_env_value("HEARTH_NB_PERMISSION_CHECK_ENABLED")