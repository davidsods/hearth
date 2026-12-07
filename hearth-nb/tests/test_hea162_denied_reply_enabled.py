"""HEA-162: HEARTH_NB_DENIED_REPLY_ENABLED templates for deny vs failed send."""

from __future__ import annotations

import pytest

from hearth_nb.action_verify import (
    MSG_SEND,
    ToolResultRecord,
    msg_send_denied,
    verify_claimed_actions,
)
from hearth_nb.approval_outcome_reply import (
    HEARTH_NB_DENIED_REPLY_ENABLED_ENV,
    MSG_DENIED_SEND,
    MSG_SEND_FAILED_AFTER_APPROVAL,
    finalize_approval_outcome_reply_if_enabled,
)
from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.finalize_reply import finalize_turn_reply

_USER = "Send an email to sam@example.com with subject Hi and body There"
_FALSE_CLAIM = "Done — I sent the email to sam@example.com."
_VAGUE = "I didn't send that — nothing was sent."


def test_flag_off_vague_negative_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(HEARTH_NB_DENIED_REPLY_ENABLED_ENV, raising=False)
    records = [
        ToolResultRecord(
            "send_email",
            "user declined",
            "skipped",
            outcome="denied",
            cause="denied",
        )
    ]
    out = finalize_approval_outcome_reply_if_enabled(_VAGUE, records)
    assert out == _VAGUE
    out2 = finalize_turn_reply(_USER, _VAGUE, tool_results=records)
    assert out2 == _VAGUE


def test_flag_off_false_claim_still_uses_main_denied_template(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(HEARTH_NB_DENIED_REPLY_ENABLED_ENV, raising=False)
    records = [
        ToolResultRecord(
            "send_email",
            "user declined",
            "skipped",
            outcome="denied",
            cause="denied",
        )
    ]
    out = verify_claimed_actions(_USER, _FALSE_CLAIM, tool_results=records)
    assert out == msg_send_denied("send_email")


def test_flag_on_deny_rewrites_vague_negative(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HEARTH_NB_DENIED_REPLY_ENABLED_ENV, "1")
    records = [
        ToolResultRecord(
            "send_email",
            "user declined",
            "skipped",
            outcome="denied",
            cause="denied",
        )
    ]
    out = finalize_turn_reply(_USER, _VAGUE, tool_results=records)
    assert out == MSG_DENIED_SEND
    assert "since you said no" in out.lower()


def test_flag_on_approve_failure_false_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HEARTH_NB_DENIED_REPLY_ENABLED_ENV, "1")
    records = [
        ToolResultRecord(
            "send_email",
            "TOOL_ERROR: SMTP down",
            "error",
            outcome="failed",
            cause="failed",
        )
    ]
    out = verify_claimed_actions(_USER, _FALSE_CLAIM, tool_results=records)
    assert out == MSG_SEND_FAILED_AFTER_APPROVAL
    assert "failed" in out.lower()


def test_flag_on_approve_success_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HEARTH_NB_DENIED_REPLY_ENABLED_ENV, "1")
    success_reply = "The email is on its way."
    records = [
        ToolResultRecord("send_email", "Email queued.", "ok", outcome="success"),
    ]
    out = finalize_turn_reply(_USER, success_reply, tool_results=records)
    assert out == success_reply


def test_flag_on_gate_decline_uses_denied_wording(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HEARTH_NB_DENIED_REPLY_ENABLED_ENV, "1")
    gate = ApprovalGate(PendingApprovalStore())
    gate.request(
        "chat-deny",
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email to Ada",
        payload={},
    )
    reply = gate.handle_user_reply("chat-deny", "no")
    assert reply == MSG_DENIED_SEND


def test_flag_on_pending_vague_gets_approval_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HEARTH_NB_DENIED_REPLY_ENABLED_ENV, "1")
    gate = ApprovalGate(PendingApprovalStore())
    prompt = gate.request(
        "chat-pend",
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email",
        payload={},
    )
    tool_body = (
        "APPROVAL_REQUIRED — do not claim the action completed. "
        f"Tell the user: {prompt}"
    )
    records = [
        ToolResultRecord(
            "send_email",
            tool_body,
            "approval_required",
            cause="approval_required",
        )
    ]
    vague = "I didn't send that."
    out = finalize_turn_reply(_USER, vague, tool_results=records)
    assert MSG_SEND not in out
    assert "Reply **yes**" in out