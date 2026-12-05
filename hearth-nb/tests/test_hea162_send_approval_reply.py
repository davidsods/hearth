"""HEA-162: approval-pending and denied sends name the action, not generic MSG_SEND."""

from __future__ import annotations

import asyncio

from hearth_nb.action_verify import (
    MSG_SEND,
    ToolResultRecord,
    msg_send_denied,
    verify_claimed_actions,
)
from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.integrity_hook import HearthIntegrityHook, TurnIntegrityState
from nanobot.agent.tools.registry import ToolRegistry
from types import SimpleNamespace

_USER = "Send an email to sam@example.com with subject Hi and body There"
_FALSE_CLAIM = "Done — I sent the email to sam@example.com."


def test_false_send_claim_with_approval_required_relays_gate_prompt() -> None:
    gate = ApprovalGate(PendingApprovalStore())
    prompt = gate.request(
        "chat-1",
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email to sam@example.com",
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
    out = verify_claimed_actions(_USER, _FALSE_CLAIM, tool_results=records)
    assert out != MSG_SEND
    assert "approval" in out.lower()
    assert "send_email" not in out  # prompt uses human summary, not tool id
    assert "Reply **yes**" in out
    assert verify_claimed_actions(_USER, out, tool_results=records) == out


def test_false_send_claim_with_denied_outcome_names_action() -> None:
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
    assert "denied" in out.lower()
    assert verify_claimed_actions(_USER, out, tool_results=records) == out


def test_finalize_turn_reply_end_to_end_approval_pending() -> None:
    gate = ApprovalGate(PendingApprovalStore())
    prompt = gate.request(
        "chat-2",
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
    out = finalize_turn_reply(_USER, _FALSE_CLAIM, tool_results=records)
    assert "approval" in out.lower()
    assert MSG_SEND not in out


def test_integrity_hook_rewrite_false_send_with_approval_pending() -> None:
    async def exercise() -> str:
        registry = ToolRegistry()
        state = TurnIntegrityState(user_text=_USER)
        gate = ApprovalGate(PendingApprovalStore())
        prompt = gate.request(
            "chat-3",
            action_type="send_email",
            impact=ImpactTag.OUTBOUND,
            summary="Send email to sam",
            payload={},
        )
        tool_body = (
            "APPROVAL_REQUIRED — do not claim the action completed. "
            f"Tell the user: {prompt}"
        )
        state.tool_results.append(
            ToolResultRecord(
                "send_email",
                tool_body,
                "approval_required",
                cause="approval_required",
            )
        )
        hook = HearthIntegrityHook(registry, state)
        ctx = SimpleNamespace(response=SimpleNamespace(should_execute_tools=False))
        return hook.finalize_content(ctx, _FALSE_CLAIM) or ""

    out = asyncio.run(exercise())
    assert "approval" in out.lower()
    assert MSG_SEND not in out