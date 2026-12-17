"""Typed get/set/delete API over selectable backends."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from hearth_nb.flags import keychain_data_protection_enabled
from hearth_nb.keychain.memory import MemoryKeychainBackend
from hearth_nb.keychain.types import (
    GOOGLE_CLIENT_SERVICE,
    GOOGLE_OAUTH_SERVICE,
    HEARTH_KEYCHAIN_ITEMS,
    KeychainError,
    validate_account,
    validate_service,
)

if TYPE_CHECKING:
    from hearth_nb.keychain.memory import KeychainBackend

_backend_override: KeychainBackend | None = None
_backend_instance: KeychainBackend | None = None


def memory_keychain_backend() -> MemoryKeychainBackend:
    return MemoryKeychainBackend()


def set_backend_for_tests(backend: KeychainBackend | None) -> None:
    """Replace the process backend (pytest only; do not use in production)."""
    global _backend_override, _backend_instance
    _backend_override = backend
    _backend_instance = None


def _default_backend() -> KeychainBackend:
    global _backend_instance
    if _backend_override is not None:
        return _backend_override
    if _backend_instance is not None:
        return _backend_instance
    if sys.platform == "darwin":
        from hearth_nb.keychain.security_framework import SecurityFrameworkBackend

        _backend_instance = SecurityFrameworkBackend()
        return _backend_instance

    raise KeychainError(
        operation="bind",
        service="",
        account="",
        detail="keychain backend requires macOS (install hearth-nb[macos])",
    )


def get_secret(service: str, account: str) -> str | None:
    """Return UTF-8 secret or ``None`` if missing. Never logs the value."""
    svc = validate_service(service, data_protection=keychain_data_protection_enabled())
    acct = validate_account(account)
    raw = _default_backend().get(svc, acct)
    if raw is None:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise KeychainError(
            operation="get",
            service=svc,
            account=acct,
            detail="stored value is not valid UTF-8",
        ) from None


def set_secret(service: str, account: str, value: str) -> None:
    """Store a UTF-8 secret. Never logs the value."""
    svc = validate_service(service, data_protection=keychain_data_protection_enabled())
    acct = validate_account(account)
    _default_backend().set(svc, acct, value.encode("utf-8"))


def delete_secret(service: str, account: str) -> bool:
    """Delete one item. Returns whether an item was removed."""
    svc = validate_service(service, data_protection=keychain_data_protection_enabled())
    acct = validate_account(account)
    return _default_backend().delete(svc, acct)


def purge_data_protection_items() -> None:
    """Delete each registered item from the data-protection Keychain."""
    from hearth_nb.keychain.security_framework import SecurityFrameworkBackend

    backend = SecurityFrameworkBackend(force_data_protection=True)
    first_error = None
    for service, account in HEARTH_KEYCHAIN_ITEMS:
        try:
            backend.delete(service, account)
        except KeychainError as exc:
            first_error = first_error or exc
    if first_error is not None:
        raise first_error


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
