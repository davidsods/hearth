"""Keychain via macOS Security.framework (PyObjC). Lazy import on darwin only."""

from __future__ import annotations

import os
import sys
from typing import Any

from hearth_nb.flags import keychain_data_protection_enabled
from hearth_nb.keychain.types import HEARTH_KEYCHAIN_ITEMS, KeychainError, validate_access_group

_ERR_SEC_SUCCESS = 0
_ERR_SEC_ITEM_NOT_FOUND = -25300
_ERR_SEC_DUPLICATE_ITEM = -25299
STORAGE_KEY_ITEM = ("hearth-storage-encryption", "aes-256-gcm-v1")


def resolve_trusted_executable_path(explicit: str | None = None) -> str:
    """Real path to the one trusted app allowed to read items we store."""
    raw = (explicit or sys.executable).strip()
    if not raw:
        raise KeychainError(
            operation="trusted_app",
            service="",
            account="",
            detail="trusted executable path is empty",
        )
    resolved = os.path.realpath(raw)
    if not os.path.isfile(resolved):
        raise KeychainError(
            operation="trusted_app",
            service="",
            account="",
            detail="trusted executable path is not a file",
        )
    return resolved


def _security_bindings(security_module: Any | None = None) -> Any:
    if security_module is not None:
        return security_module
    if sys.platform != "darwin":
        raise KeychainError(
            operation="bind",
            service="",
            account="",
            detail="Security framework is only available on macOS",
        )
    try:
        import Security  # pyobjc-framework-Security (MIT)
    except ImportError as exc:
        raise KeychainError(
            operation="bind",
            service="",
            account="",
            detail="pyobjc-framework-Security is not installed",
        ) from exc
    return Security


def _raise_on_status(
    status: int,
    *,
    operation: str,
    service: str,
    account: str,
    detail: str,
) -> None:
    if status != _ERR_SEC_SUCCESS:
        raise KeychainError(
            operation=operation,
            service=service,
            account=account,
            status=status,
            detail=detail,
        )


def create_trusted_app_access(Security: Any, executable_path: str | None, *, descriptor: str) -> Any:
    """``SecAccessCreate(descriptor, trustedList, &access)`` with one trusted application (None = caller)."""
    status, trusted = Security.SecTrustedApplicationCreateFromPath(executable_path, None)
    if status != _ERR_SEC_SUCCESS or trusted is None:
        raise KeychainError(
            operation="trusted_app",
            service="",
            account="",
            status=status if status != _ERR_SEC_SUCCESS else None,
            detail="SecTrustedApplicationCreateFromPath failed",
        )
    trusted_list = [trusted]
    # PyObjC: OSStatus return + SecAccessRef out-parameter (arg order matches Security.framework).
    status, access = Security.SecAccessCreate(descriptor, trusted_list, None)
    if status != _ERR_SEC_SUCCESS or access is None:
        raise KeychainError(
            operation="access",
            service="",
            account="",
            status=status if status != _ERR_SEC_SUCCESS else None,
            detail="SecAccessCreate failed",
        )
    return access


def _base_query(Security: Any, service: str, account: str) -> dict[Any, Any]:
    return {
        Security.kSecClass: Security.kSecClassGenericPassword,
        Security.kSecAttrService: service,
        Security.kSecAttrAccount: account,
        Security.kSecAttrSynchronizable: False,
    }


def _data_protection_attributes(Security: Any) -> dict[Any, Any]:
    task = Security.SecTaskCreateFromSelf(None)
    groups = None
    if task is not None:
        groups, _ = Security.SecTaskCopyValueForEntitlement(task, "keychain-access-groups", None)
    return {
        Security.kSecUseDataProtectionKeychain: True,
        Security.kSecAttrAccessGroup: validate_access_group(groups),
    }


def _sec_item_add(Security: Any, attrs: dict[Any, Any]) -> int:
    result = Security.SecItemAdd(attrs, None)
    return result[0] if isinstance(result, tuple) else result


def _add_attributes(
    Security: Any,
    *,
    service: str,
    account: str,
    value: bytes,
    access: Any,
) -> dict[Any, Any]:
    attrs: dict[Any, Any] = _base_query(Security, service, account)
    attrs[Security.kSecValueData] = value
    attrs[Security.kSecAttrAccessible] = Security.kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
    attrs[Security.kSecAttrAccess] = access
    attrs[Security.kSecAttrLabel] = f"hearth:{service}"
    return attrs


class SecurityFrameworkBackend:
    """``SecItem*`` generic password backend (no subprocess)."""

    __slots__ = ("_security_module", "_trusted_executable_path", "_force_data_protection")

    def __init__(
        self,
        *,
        trusted_executable_path: str | None = None,
        security_module: Any | None = None,
        force_data_protection: bool = False,
    ) -> None:
        self._trusted_executable_path = trusted_executable_path
        self._security_module = security_module
        self._force_data_protection = force_data_protection

    def _security(self) -> Any:
        return _security_bindings(self._security_module)

    def _trusted_path(self) -> str | None:
        if self._trusted_executable_path is None:
            return None  # Trust the running Mach-O (HearthNBHost when embedded), not sys.executable.
        return resolve_trusted_executable_path(self._trusted_executable_path)

    def _use_data_protection(self) -> bool:
        return self._force_data_protection or keychain_data_protection_enabled()

    def get(self, service: str, account: str) -> bytes | None:
        Security = self._security()
        query = _base_query(Security, service, account)
        if (service, account) == STORAGE_KEY_ITEM or self._use_data_protection():
            if not all(hasattr(Security, attr) for attr in ("kSecUseAuthenticationUI", "kSecUseAuthenticationUIFail")):
                raise KeychainError(
                    operation="get", service=service, account=account, detail="kSecUseAuthenticationUIFail unavailable",
                )
            query.update(_data_protection_attributes(Security))
        query[Security.kSecReturnData] = True
        query[Security.kSecMatchLimit] = Security.kSecMatchLimitOne
        if hasattr(Security, "kSecUseAuthenticationUIFail"):
            query[Security.kSecUseAuthenticationUI] = Security.kSecUseAuthenticationUIFail

        status, result = Security.SecItemCopyMatching(query, None)
        if status == _ERR_SEC_ITEM_NOT_FOUND:
            return None
        if status != _ERR_SEC_SUCCESS:
            raise KeychainError(operation="get", service=service, account=account, status=status)
        if result is None:
            return None
        if isinstance(result, (bytes, bytearray)):
            return bytes(result)
        try:
            return memoryview(result).tobytes()  # PyObjC bridges CFData as an NSData buffer.
        except TypeError:
            pass
        raise KeychainError(
            operation="get",
            service=service,
            account=account,
            detail="unexpected keychain payload type",
        )

    def set(self, service: str, account: str, value: bytes) -> None:
        if (service, account) == STORAGE_KEY_ITEM:
            raise KeychainError(
                operation="set", service=service, account=account, detail="storage keys are create-only",
            )
        Security = self._security()
        if self._use_data_protection():
            if (service, account) not in HEARTH_KEYCHAIN_ITEMS:
                raise KeychainError(
                    operation="set", service=service, account=account,
                    detail="item not registered for data-protection Keychain",
                )
            query = _base_query(Security, service, account) | _data_protection_attributes(Security)
            attrs = {
                Security.kSecValueData: value,
                Security.kSecAttrAccessible: Security.kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
            }
            status = _sec_item_add(Security, query | attrs)
            detail = "SecItemAdd failed"
            if status == _ERR_SEC_DUPLICATE_ITEM:
                status = Security.SecItemUpdate(query, attrs)
                detail = "SecItemUpdate failed"
            _raise_on_status(status, operation="set", service=service, account=account, detail=detail)
            return

        trusted_path = self._trusted_path()
        descriptor = f"hearth:{service}"
        access = create_trusted_app_access(Security, trusted_path, descriptor=descriptor)
        attrs = _add_attributes(
            Security,
            service=service,
            account=account,
            value=value,
            access=access,
        )

        status = _sec_item_add(Security, attrs)
        if status == _ERR_SEC_DUPLICATE_ITEM:
            delete_query = _base_query(Security, service, account)
            del_status = Security.SecItemDelete(delete_query)
            _raise_on_status(
                del_status,
                operation="delete",
                service=service,
                account=account,
                detail="SecItemDelete failed before ACL re-add",
            )
            status = _sec_item_add(Security, attrs)
        _raise_on_status(
            status,
            operation="set",
            service=service,
            account=account,
            detail="SecItemAdd failed",
        )

    def add_storage_key(self, value: bytes) -> None:
        """Create the device-only storage key and preserve any existing key."""
        Security = self._security()
        service, account = STORAGE_KEY_ITEM
        attrs = _base_query(Security, service, account) | _data_protection_attributes(Security)
        attrs[Security.kSecValueData] = value
        attrs[Security.kSecAttrAccessible] = Security.kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        status = _sec_item_add(Security, attrs)
        if status != _ERR_SEC_DUPLICATE_ITEM:
            _raise_on_status(status, operation="add", service=service, account=account, detail="SecItemAdd failed")

    def delete(self, service: str, account: str) -> bool:
        Security = self._security()
        query = _base_query(Security, service, account)
        if self._use_data_protection():
            query.update(_data_protection_attributes(Security))
        status = Security.SecItemDelete(query)
        if status == _ERR_SEC_ITEM_NOT_FOUND:
            return False
        if status != _ERR_SEC_SUCCESS:
            raise KeychainError(operation="delete", service=service, account=account, status=status)
        return True
