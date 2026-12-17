"""Shared keychain types and validation."""

from __future__ import annotations

import re
from collections.abc import Sequence

# First consumer: HEA-258 Google read-only connect.
GOOGLE_OAUTH_SERVICE = "hearth-google-oauth"
GOOGLE_CLIENT_SERVICE = "hearth-google-client"
TAVILY_KEYCHAIN_SERVICE = "hearth-tavily"
TAVILY_KEYCHAIN_ACCOUNT = "api-key"
TELEGRAM_BOT_TOKEN_ACCOUNT = "bot-token"
TELEGRAM_TEST_BOT_SERVICES = (
    "hearth_test_davidsods_bot",
    *(f"hearth_test_{index}_davidsods_bot" for index in range(1, 10)),
)

# Fixed service/account pairs for data-protection writes and purge.
HEARTH_KEYCHAIN_ITEMS = (
    (GOOGLE_OAUTH_SERVICE, "default"),
    (GOOGLE_OAUTH_SERVICE, "refresh"),
    (GOOGLE_CLIENT_SERVICE, "desktop"),
    (GOOGLE_CLIENT_SERVICE, "client-id"),
    (GOOGLE_CLIENT_SERVICE, "client-secret"),
    (TAVILY_KEYCHAIN_SERVICE, TAVILY_KEYCHAIN_ACCOUNT),
    *((service, TELEGRAM_BOT_TOKEN_ACCOUNT) for service in TELEGRAM_TEST_BOT_SERVICES),
    *(("hearth.telegram-roundtrip", account) for account in ("api_id", "api_hash", "session")),
)

ALLOWED_SERVICES = frozenset({GOOGLE_OAUTH_SERVICE, GOOGLE_CLIENT_SERVICE})
_DATA_PROTECTION_SERVICES = frozenset(service for service, _ in HEARTH_KEYCHAIN_ITEMS)

ERR_SEC_MISSING_ENTITLEMENT = -34018
MISSING_ENTITLEMENT_DETAIL = "missing entitlement for the com.hearth.app data-protection Keychain group"

_ACCOUNT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_ACCESS_GROUP_RE = re.compile(r"[A-Z0-9]{10}\.com\.hearth\.app")


class KeychainError(Exception):
    """Keychain operation failed. Never carries secret bytes or values."""

    def __init__(
        self,
        *,
        operation: str,
        service: str,
        account: str,
        status: int | None = None,
        detail: str | None = None,
    ) -> None:
        self.operation = operation
        self.service = service
        self.account = account
        self.status = status if type(status) is int else None
        self.detail = MISSING_ENTITLEMENT_DETAIL if self.status == ERR_SEC_MISSING_ENTITLEMENT else detail
        parts = [f"keychain {operation} failed", f"service={service!r}", f"account={account!r}"]
        if self.status is not None:
            parts.append(f"status={self.status}")
        if self.detail:
            parts.append(self.detail)
        super().__init__(" ".join(parts))


def validate_access_group(groups: object) -> str:
    if isinstance(groups, Sequence):
        matches = {group for group in groups if isinstance(group, str) and _ACCESS_GROUP_RE.fullmatch(group)}
        if len(matches) == 1:
            return matches.pop()
    raise KeychainError(operation="bind", service="", account="", status=ERR_SEC_MISSING_ENTITLEMENT)


def validate_service(service: str, *, data_protection: bool = False) -> str:
    allowed = _DATA_PROTECTION_SERVICES if data_protection else ALLOWED_SERVICES
    if service not in allowed:
        raise KeychainError(
            operation="validate",
            service=service,
            account="",
            detail="service not in Hearth keychain namespace allowlist",
        )
    return service


def validate_account(account: str) -> str:
    cleaned = account.strip()
    if not cleaned or not _ACCOUNT_RE.fullmatch(cleaned):
        raise KeychainError(
            operation="validate",
            service="",
            account=account,
            detail="account must be 1-64 alnum/._- characters",
        )
    return cleaned
