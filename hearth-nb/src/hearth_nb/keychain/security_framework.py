"""Keychain via macOS Security.framework (PyObjC). Lazy import on darwin only."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

from hearth_nb.keychain.types import KeychainError

if TYPE_CHECKING:
    from hearth_nb.keychain.memory import KeychainBackend

_ERR_SEC_SUCCESS = 0
_ERR_SEC_ITEM_NOT_FOUND = -25300
_ERR_SEC_DUPLICATE_ITEM = -25299


def _security_bindings() -> Any:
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


def _access_control(Security: Any) -> Any:
    """Item-level protection without ``security add-generic-password -A``.

    ``SecAccessControlCreateWithFlags`` with ``kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly``
    and no ``kSecAccessControlPrivateKeyUsage`` / device-passcode flags. macOS records the
    **code identity of the creating process** on the item ACL (trusted application list).

    **Limit (non-sandboxed Python):** the trusted identity is the interpreter binary that
    called ``SecItemAdd`` (e.g. ``venv-nb/bin/python3``), not ``Hearth.app``. Reads from
    another binary, venv, or unsigned copy prompt or fail. LaunchAgent must use the same
    interpreter path that stored the secret. Sandboxed ``Hearth.app`` with a shared
    ``keychain-access-groups`` entitlement is follow-up work (HEA-258).
    """
    control, error = Security.SecAccessControlCreateWithFlags(
        None,
        Security.kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
        0,
        None,
    )
    if control is None:
        status = int(error.code()) if error is not None else None
        raise KeychainError(
            operation="access_control",
            service="",
            account="",
            status=status,
            detail="SecAccessControlCreateWithFlags failed",
        )
    return control


def _base_query(Security: Any, service: str, account: str) -> dict[Any, Any]:
    return {
        Security.kSecClass: Security.kSecClassGenericPassword,
        Security.kSecAttrService: service,
        Security.kSecAttrAccount: account,
        Security.kSecAttrSynchronizable: False,
    }


class SecurityFrameworkBackend:
    """``SecItem*`` generic password backend (no subprocess)."""

    def get(self, service: str, account: str) -> bytes | None:
        Security = _security_bindings()
        query = _base_query(Security, service, account)
        query[Security.kSecReturnData] = True
        query[Security.kSecMatchLimit] = Security.kSecMatchLimitOne
        # Non-interactive reads for launchd: fail instead of prompting.
        if hasattr(Security, "kSecUseAuthenticationUIFail"):
            query[Security.kSecUseAuthenticationUI] = Security.kSecUseAuthenticationUIFail

        result, status = Security.SecItemCopyMatching(query, None)
        if status == _ERR_SEC_ITEM_NOT_FOUND:
            return None
        if status != _ERR_SEC_SUCCESS:
            raise KeychainError(operation="get", service=service, account=account, status=status)
        if result is None:
            return None
        if isinstance(result, (bytes, bytearray)):
            return bytes(result)
        if isinstance(result, memoryview):
            return result.tobytes()
        raise KeychainError(
            operation="get",
            service=service,
            account=account,
            detail="unexpected keychain payload type",
        )

    def set(self, service: str, account: str, value: bytes) -> None:
        Security = _security_bindings()
        access = _access_control(Security)
        attrs: dict[Any, Any] = _base_query(Security, service, account)
        attrs[Security.kSecValueData] = value
        attrs[Security.kSecAttrAccessControl] = access
        attrs[Security.kSecAttrLabel] = f"hearth:{service}"

        status = Security.SecItemAdd(attrs, None)
        if status == _ERR_SEC_DUPLICATE_ITEM:
            update_query = _base_query(Security, service, account)
            update_payload = {Security.kSecValueData: value}
            status = Security.SecItemUpdate(update_query, update_payload)
        if status != _ERR_SEC_SUCCESS:
            raise KeychainError(operation="set", service=service, account=account, status=status)

    def delete(self, service: str, account: str) -> bool:
        Security = _security_bindings()
        query = _base_query(Security, service, account)
        status = Security.SecItemDelete(query)
        if status == _ERR_SEC_ITEM_NOT_FOUND:
            return False
        if status != _ERR_SEC_SUCCESS:
            raise KeychainError(operation="delete", service=service, account=account, status=status)
        return True