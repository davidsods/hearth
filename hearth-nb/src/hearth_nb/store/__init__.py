"""Unified ``hearth.db`` storage with numbered migrations (HEA-243)."""

from hearth_nb.store.db import (
    HearthDbHandle,
    SchemaTooNewError,
    apply_migrations,
    get_hearth_db,
    open_hearth_connection,
    reset_hearth_db_cache_for_tests,
    resolve_hearth_db_path,
)

__all__ = [
    "HearthDbHandle",
    "SchemaTooNewError",
    "apply_migrations",
    "get_hearth_db",
    "open_hearth_connection",
    "reset_hearth_db_cache_for_tests",
    "resolve_hearth_db_path",
]