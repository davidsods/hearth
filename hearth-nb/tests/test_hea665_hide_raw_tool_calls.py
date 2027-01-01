"""HEA-665 coverage for verified tool results alongside raw model markup."""

import pytest

from hearth_nb.action_verify import ToolResultRecord
from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.finalize_reply import finalize_turn_reply


def test_hea665_keeps_genuine_approval_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_HIDE_RAW_TOOL_CALLS_ENABLED", "1")
    gate = ApprovalGate(PendingApprovalStore())
    prompt = gate.request(
        "hea665-test-chat",
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email to sam@example.com",
        payload={},
    )
    record = ToolResultRecord(
        "send_email",
        f"APPROVAL_REQUIRED — do not claim the action completed. Tell the user: {prompt}",
        "approval_required",
        cause="approval_required",
    )
    mock_reply = (
        '<function_\ncalls><in\nvoke name="send_email">'
        '<parameter name="to">sam@example.com</parameter>'
    )

    reply = finalize_turn_reply(
        "Send an email to sam@example.com with subject Hi and body There",
        mock_reply,
        tool_results=[record],
    )

    assert "Reply **yes**" in prompt
    assert reply == prompt


def test_hea665_keeps_verified_reminder_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_HIDE_RAW_TOOL_CALLS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    confirmation = "Reminder set for tomorrow at 9 am: water the fern."
    record = ToolResultRecord("add_reminder", confirmation, "ok")
    mock_reply = (
        '<invoke name="add_reminder">'
        '<parameter name="title">water the fern</parameter></invoke>'
    )

    reply = finalize_turn_reply(
        "Remind me tomorrow at 9 am to water the fern.",
        mock_reply,
        tool_results=[record],
    )

    assert reply == confirmation
