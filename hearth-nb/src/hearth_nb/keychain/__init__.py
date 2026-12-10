"""macOS Keychain backend for Hearth secrets (HEA-258 prerequisite).

Uses PyObjC Security framework on darwin (no ``security`` CLI, no argv secrets).
Google OAuth is the first consumer; Telegram/Tavily keychain fallbacks are unchanged.
"""

from __future__ import annotations

from hearth_nb.keychain.api import (
    GOOGLE_CLIENT_SERVICE,
    GOOGLE_OAUTH_SERVICE,
    KeychainError,
    delete_secret,
    get_secret,
    memory_keychain_backend,
    set_backend_for_tests,
    set_secret,
)

__all__ = [
    "GOOGLE_CLIENT_SERVICE",
    "GOOGLE_OAUTH_SERVICE",
    "KeychainError",
    "delete_secret",
    "get_secret",
    "memory_keychain_backend",
    "set_backend_for_tests",
    "set_secret",
]