"""Drive the persisted password bridge with a synthetic op on an isolated PATH."""

import os
import shlex
from pathlib import Path
from unittest.mock import patch

from hearth_nb.approvals import ApprovalGate
from hearth_nb.approvals_store import ApprovalsStore
from hearth_nb.store.db import drop_hearth_db_handle
from hearth_nb.tools.password_manager import PasswordManagerBridge, PasswordProvider

SITE = "example.com"
ACCOUNT = "synthetic@example.com"
REFERENCE = "op://synthetic/example/password"
PASSWORD = " synthetic-password\r\n"
DIAGNOSTIC = "synthetic-op-diagnostic"


def run_password_manager_fixture(directory: Path, scenario: str) -> str:
    database = directory / "approvals.db"
    try:
        with patch.dict(os.environ, {"PATH": str(directory)}):
            return _exercise(directory, ApprovalGate(ApprovalsStore.open(db_path=database)), scenario)
    finally:
        drop_hearth_db_handle(database)


def _exercise(directory: Path, gate: ApprovalGate, scenario: str) -> str:
    op = directory / "op"
    calls = directory / "op-calls"
    if scenario != "missing":
        op.write_text(
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$@\" >> {shlex.quote(str(calls))}\n"
            + f"printf '%s' {shlex.quote(PASSWORD)}\n"
            + f"printf '%s' {shlex.quote(DIAGNOSTIC)} >&2\n"
            + ("exit 1\n" if scenario == "signed-out" else ""),
            encoding="utf-8",
        )
        op.chmod(0o700)

    received = []
    lookup = {"user_id": "owner", "provider": PasswordProvider.ONE_PASSWORD, "site": SITE, "account": ACCOUNT}
    if scenario == "success":
        assert "not configured" in PasswordManagerBridge(gate).request("chat", **lookup)
        assert gate.get_pending("chat") is None
    bridge = PasswordManagerBridge(
        gate, one_password=(SITE, ACCOUNT, REFERENCE), on_password=received.append
    )
    if scenario == "success":
        assert "not configured" in bridge.request("chat", **{**lookup, "account": "other@example.com"})
        assert gate.get_pending("chat") is None
        assert received == [] and not calls.exists()

    prompt = bridge.request("chat", **lookup)
    pending = gate.get_pending("chat")
    assert pending is not None and pending.action_id is not None
    approval_id = pending.action_id
    initial = gate.store.get_by_id(approval_id)
    assert initial is not None and initial.status == "pending"
    assert all(part in prompt for part in (SITE, ACCOUNT, f"yes:{approval_id}"))

    def reply(text: str, sender: str = "owner") -> str:
        return gate.handle_password_read_reply("chat", approval_id, text, user_id=sender)

    yes = f"yes:{approval_id}"
    if scenario == "success":
        assert reply(yes) == prompt
        assert gate.store.get_by_id(approval_id) == initial
        assert received == [] and not calls.exists()
    assert gate.mark_confirm_delivered(approval_id, chat_id="chat", user_id="owner")
    delivered = gate.store.get_by_id(approval_id)
    assert delivered is not None and delivered.status == "pending" and delivered.extra["confirm_delivered_at"]
    if scenario == "success":
        assert reply("yes") == prompt
        assert "does not match a pending approval" in reply(yes, "other")
        assert gate.store.get_by_id(approval_id) == delivered
    if scenario == "reconfigured":
        PasswordManagerBridge(
            gate, one_password=(SITE, ACCOUNT, "op://synthetic/replacement/password"),
            on_password=received.append,
        )
    assert received == [] and not calls.exists()

    outcome = reply("no" if scenario == "denied" else yes)
    row = gate.store.get_by_id(approval_id)
    assert row is not None
    if scenario == "denied":
        assert row.status == "denied" and row.outcome_message is None
        assert "does not match a pending approval" in reply(yes)
    else:
        assert row.status == "executed" and row.outcome_message == outcome
        assert reply(yes) == outcome
    assert gate.store.get_by_id(approval_id) == row
    if scenario in {"success", "signed-out"}:
        assert calls.read_text(encoding="utf-8").splitlines() == ["read", "--no-newline", REFERENCE]
    else:
        assert not calls.exists()
    assert received == ([PASSWORD] if scenario == "success" else [])
    for private in (PASSWORD.strip(), DIAGNOSTIC, REFERENCE):
        assert all(private not in surface for surface in (prompt, outcome, repr(row)))
        assert private.encode() not in (directory / "approvals.db").read_bytes()
    return outcome
