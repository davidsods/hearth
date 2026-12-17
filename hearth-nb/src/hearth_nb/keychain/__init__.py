"""macOS Keychain backend for Hearth secrets (HEA-258 prerequisite).

Uses PyObjC Security framework on darwin (no ``security`` CLI, no argv secrets).
Supports login and data-protection Keychain items.
"""

from __future__ import annotations

from hearth_nb.keychain.api import (
    GOOGLE_CLIENT_SERVICE,
    GOOGLE_OAUTH_SERVICE,
    HEARTH_KEYCHAIN_ITEMS,
    KeychainError,
    delete_secret,
    get_secret,
    memory_keychain_backend,
    purge_data_protection_items,
    set_backend_for_tests,
    set_secret,
)

__all__ = [
    "GOOGLE_CLIENT_SERVICE",
    "GOOGLE_OAUTH_SERVICE",
    "HEARTH_KEYCHAIN_ITEMS",
    "KeychainError",
    "delete_secret",
    "get_secret",
    "memory_keychain_backend",
    "purge_data_protection_items",
    "set_backend_for_tests",
    "set_secret",
]
