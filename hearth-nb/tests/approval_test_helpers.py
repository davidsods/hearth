"""Hermetic tests: simulate channel delivery before user yes (not production code)."""

from __future__ import annotations

from hearth_nb.approvals import ApprovalGate, parse_bound_confirmation, parse_confirmation


def simulate_confirm_delivered_before_user_reply(
    gate: ApprovalGate,
    chat_id: str,
    text: str,
) -> None:
    """Mark the pending confirm delivered as if the prior outbound send succeeded."""
    if not gate.has_pending(chat_id):
        return
    pending = gate.get_pending(chat_id)
    if pending is None:
        return
    parsed = parse_bound_confirmation(text)
    if parsed is not None:
        approved, bound_id = parsed
        if not approved:
            return
        approval_id = bound_id or pending.action_id
        if approval_id:
            gate.mark_confirm_delivered(
                approval_id,
                chat_id=str(chat_id),
                user_id=pending.user_id or None,
            )
        return
    if parse_confirmation(text) is True:
        gate.mark_confirm_shown(str(chat_id))


def handle_user_reply_with_delivery(
    gate: ApprovalGate,
    chat_id: str,
    text: str,
    *,
    user_id: str | None = None,
) -> str | None:
    simulate_confirm_delivered_before_user_reply(gate, chat_id, text)
    return gate.handle_user_reply(chat_id, text, user_id=user_id)