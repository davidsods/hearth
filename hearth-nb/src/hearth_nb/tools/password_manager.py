"""Internal, status-only password lookup through the persisted approval gate."""

from collections.abc import Callable
from enum import StrEnum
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


class PasswordManagerBridge:
    """Use a trusted, read-only adapter. The adapter must keep its own output private."""

    def __init__(
        self,
        gate: ApprovalGate,
        read: Callable[[PasswordProvider, str, str], object],
    ) -> None:
        self._gate = gate
        self._read = read
        gate.register_executor(PASSWORD_READ_ACTION, self._execute)

    def request(
        self, chat_id: str, *, user_id: str, provider: PasswordProvider, site: str, account: str
    ) -> str:
        """Request a lookup using only the site and account labels, without credentials."""
        if not site.strip() or not account.strip() or not site.isprintable() or not account.isprintable():
            return "Enter a site and an account on a single line."
        provider = PasswordProvider(provider)
        return self._gate.request(
            chat_id,
            action_type=PASSWORD_READ_ACTION,
            impact=ImpactTag.BEHAVIOR,
            summary=f"look up the password for account {account!r} at site {site!r}",
            payload={"provider": provider.value, "site": site, "account": account},
            user_id=user_id,
        )

    def _execute(self, args: dict[str, Any]) -> str:
        provider = PasswordProvider(args["provider"])
        try:
            self._read(provider, args["site"], args["account"])
        except FileNotFoundError:
            return _SETUP_GUIDANCE[provider]
        except Exception:  # noqa: BLE001 # Adapter exceptions can contain credentials.
            return "The password lookup failed."
        return "Password lookup completed."
