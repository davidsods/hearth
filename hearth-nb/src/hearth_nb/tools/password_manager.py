"""Internal, status-only password lookup through the persisted approval gate."""

import subprocess
from collections.abc import Callable
from enum import StrEnum
from secrets import token_urlsafe
from typing import Any

from hearth_nb.approvals import ApprovalGate, ImpactTag
from hearth_nb.approvals_store import PASSWORD_READ_ACTION


class PasswordProvider(StrEnum):
    ONE_PASSWORD = "1password"
    KEEPASSXC = "keepassxc"


_SETUP_GUIDANCE = {
    PasswordProvider.ONE_PASSWORD: (
        "Install the 1Password CLI (op), then sign in or connect it to the 1Password desktop app. "
        "Request a new approval to try again."
    ),
    PasswordProvider.KEEPASSXC: (
        "Install KeePassXC with its command-line tool (keepassxc-cli), then set up a local password "
        "database. Request a new approval to try again."
    ),
}
_NOT_CONFIGURED = "A password lookup is not configured for that site and account."
_LOOKUP_FAILED = "The password lookup failed."


class PasswordManagerBridge:
    """Use a trusted, read-only adapter. The adapter must keep its own output private."""

    def __init__(
        self,
        gate: ApprovalGate,
        read: Callable[[PasswordProvider, str, str], object] | None = None,
        *,
        one_password: tuple[str, str, str] | None = None,
        on_password: Callable[[str], None] | None = None,
    ) -> None:
        """Opt in with a trusted (site, account, password-field reference) and private sink."""
        if one_password is not None:
            if read is not None or not callable(on_password):
                raise ValueError("Configure 1Password with a private callback and no other adapter.")
            if not one_password[2].startswith("op://"):
                raise ValueError("Configure 1Password with a secret reference.")
        elif on_password is not None:
            raise ValueError("Configure a 1Password binding for the callback.")
        self._gate = gate
        self._read = read
        self._one_password = one_password
        self._on_password = on_password
        # A pending approval cannot carry over to a newly configured reference or callback.
        self._binding_id = token_urlsafe(24) if one_password is not None else None
        if read is not None or one_password is not None:
            gate.register_executor(PASSWORD_READ_ACTION, self._execute)

    def request(
        self, chat_id: str, *, user_id: str, provider: PasswordProvider, site: str, account: str
    ) -> str:
        """Request a lookup using only the site and account labels, without credentials."""
        if not site.strip() or not account.strip() or not site.isprintable() or not account.isprintable():
            return "Enter a site and an account on a single line."
        provider = PasswordProvider(provider)
        payload = {"provider": provider.value, "site": site, "account": account}
        if self._one_password is not None:
            if provider != PasswordProvider.ONE_PASSWORD or (site, account) != self._one_password[:2]:
                return _NOT_CONFIGURED
            assert self._binding_id is not None
            payload["binding_id"] = self._binding_id
        elif self._read is None:
            return _NOT_CONFIGURED
        return self._gate.request(
            chat_id,
            action_type=PASSWORD_READ_ACTION,
            impact=ImpactTag.BEHAVIOR,
            summary=f"look up the password for account {account!r} at site {site!r}",
            payload=payload,
            user_id=user_id,
        )

    def _execute(self, args: dict[str, Any]) -> str:
        provider = PasswordProvider(args["provider"])
        site, account = args["site"], args["account"]
        if args.get("binding_id") != self._binding_id:
            return "The password lookup configuration changed. Request a new approval to try again."
        if self._one_password is not None:
            if provider != PasswordProvider.ONE_PASSWORD or (site, account) != self._one_password[:2]:
                return _NOT_CONFIGURED
            return self._execute_op(site, self._one_password[2])
        if self._read is None:
            return _NOT_CONFIGURED
        try:
            self._read(provider, site, account)
        except FileNotFoundError:
            return _SETUP_GUIDANCE[provider]
        except Exception:  # noqa: BLE001 # Adapter exceptions can contain credentials.
            return _LOOKUP_FAILED
        return "Password lookup completed."

    def _execute_op(self, site: str, reference: str) -> str:
        assert self._on_password is not None
        try:
            result = subprocess.run(
                ["op", "read", "--no-newline", reference],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except FileNotFoundError:
            return _SETUP_GUIDANCE[PasswordProvider.ONE_PASSWORD]
        except (OSError, subprocess.TimeoutExpired):
            return _LOOKUP_FAILED
        if result.returncode:
            return _SETUP_GUIDANCE[PasswordProvider.ONE_PASSWORD]
        try:
            self._on_password(result.stdout.decode("utf-8"))
        except Exception:  # noqa: BLE001 # Callback exceptions can contain the password.
            return _LOOKUP_FAILED
        return f"Got your login for {site}"
