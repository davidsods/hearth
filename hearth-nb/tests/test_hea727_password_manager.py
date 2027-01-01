"""Exercise the internal password bridge and real SQLite approval lifecycle."""

import logging
from pathlib import Path

import pytest
import yaml
from hearth_nb.approvals import ApprovalGate
from hearth_nb.approvals_store import ApprovalsStore

_DATASET = Path(__file__).resolve().parents[2] / "evals/features/hea727-password-manager-bridge.yaml"
_FIXTURE = yaml.safe_load(_DATASET.read_text())["cases"][0]["metadata"]["password_bridge"]


@pytest.mark.parametrize("scenario", _FIXTURE["scenarios"], ids=lambda case: case["name"])
def test_password_lookup_requires_delivered_bound_approval_and_returns_only_status(
    scenario, tmp_path, caplog
):
    from hearth_nb.tools.password_manager import PasswordManagerBridge, PasswordProvider

    caplog.set_level(logging.DEBUG)
    gate = ApprovalGate(ApprovalsStore.open(db_path=tmp_path / "hearth.db"))
    site, account, secret = (_FIXTURE[key] for key in ("site", "account", "secret"))
    provider = PasswordProvider(scenario["provider"])
    calls = []

    def read(requested_provider, requested_site, requested_account):
        calls.append((requested_provider, requested_site, requested_account))
        if scenario["adapter"] == "missing":
            raise FileNotFoundError(secret)
        if scenario["adapter"] == "error":
            raise RuntimeError(secret)
        return secret

    bridge = PasswordManagerBridge(gate, read)
    prompt = bridge.request("chat", user_id="owner", provider=provider, site=site, account=account)
    pending = gate.get_pending("chat")
    assert pending is not None
    approval_id = pending.action_id
    assert all(part in prompt for part in (site, account, f"yes:{approval_id}"))
    assert secret not in prompt

    initial = gate.store.get_by_id(approval_id)
    assert initial is not None
    assert initial.status == "pending"
    assert secret not in repr(initial)
    assert calls == []

    for step in scenario["steps"]:
        before = gate.store.get_by_id(approval_id)
        if step.get("deliver"):
            assert gate.mark_confirm_delivered(approval_id, chat_id="chat", user_id="owner")
            delivered = gate.store.get_by_id(approval_id)
            assert delivered is not None
            assert delivered.extra["confirm_delivered_at"]
            assert delivered.status == "pending"
            assert calls == []
            continue

        chat = step.get("chat", "chat")
        sender = step.get("sender", "owner")
        text = step["reply"].format(id=approval_id)
        if step.get("generic"):
            result = gate.handle_user_reply(chat, text, user_id=sender)
        else:
            result = gate.handle_password_read_reply(chat, approval_id, text, user_id=sender)
        row = gate.store.get_by_id(approval_id)
        assert row is not None
        assert row.status == step["status"]
        assert calls == [(provider, site, account)] * step["calls"]
        assert isinstance(result, str)
        assert secret not in result
        assert secret not in repr(row)
        assert secret not in caplog.text

        if step.get("shows_prompt"):
            assert result == prompt
        if "contains" in step:
            assert step["contains"] in result
        if "outcome" in step:
            assert result == row.outcome_message == step["outcome"]
        else:
            assert row.outcome_message is None
        if before is not None and step["status"] == before.status:
            assert row == before
