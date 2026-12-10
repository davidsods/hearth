"""Hermetic tests: simulate channel delivery before user yes (not production code)."""

from __future__ import annotations

from hearth_nb.approvals import ApprovalGate, parse_bound_confirmation, parse_confirmation


def simulate_confirm_prompt_delivered_for_test(
    gate: ApprovalGate,
    chat_id: str,
    *,
    reply: str | None = None,
    user_id: str | None = None,
) -> None:
    """Mark pending confirm delivered using the same helper as production outbound paths."""
    from hearth_nb.approvals import current_approval_user_id
    from hearth_nb.shortcut_reply import mark_confirm_delivered_for_outbound_reply

    pending = gate.get_pending(str(chat_id))
    if pending is None:
        return
    body = reply if reply is not None else str(pending.payload.get("confirm_prompt") or "")
    mark_confirm_delivered_for_outbound_reply(
        gate,
        str(chat_id),
        body,
        user_id=user_id or pending.user_id or current_approval_user_id(chat_id),
    )


def simulate_confirm_delivered_before_user_reply(
    gate: ApprovalGate,
    chat_id: str,
    text: str,
) -> None:
    """When a test user says yes/no, pretend the prior confirm text was already delivered."""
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
        simulate_confirm_prompt_delivered_for_test(gate, chat_id)


def handle_user_reply_with_delivery(
    gate: ApprovalGate,
    chat_id: str,
    text: str,
    *,
    user_id: str | None = None,
) -> str | None:
    simulate_confirm_delivered_before_user_reply(gate, chat_id, text)
    return gate.handle_user_reply(chat_id, text, user_id=user_id)