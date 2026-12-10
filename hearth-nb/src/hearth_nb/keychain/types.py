"""Shared keychain types and validation."""

from __future__ import annotations

import re

# First consumer: HEA-258 Google read-only connect.
GOOGLE_OAUTH_SERVICE = "hearth-google-oauth"
GOOGLE_CLIENT_SERVICE = "hearth-google-client"

ALLOWED_SERVICES = frozenset({GOOGLE_OAUTH_SERVICE, GOOGLE_CLIENT_SERVICE})

_ACCOUNT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")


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
        self.status = status
        self.detail = detail
        parts = [f"keychain {operation} failed", f"service={service!r}", f"account={account!r}"]
        if status is not None:
            parts.append(f"status={status}")
        if detail:
            parts.append(detail)
        super().__init__(" ".join(parts))


def validate_service(service: str) -> str:
    if service not in ALLOWED_SERVICES:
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