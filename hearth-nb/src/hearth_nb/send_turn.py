"""Deterministic outbound send before the model (HEA-53 fixed code path)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from hearth_nb.intent_router import TurnIntent

if TYPE_CHECKING:
    from nanobot.agent.tools.registry import ToolRegistry

    from hearth_nb.integrity_hook import TurnIntegrityState
    from hearth_nb.tracing_hook import TracingHook


@dataclass
class SendTurnSetup:
    early_reply: str | None = None


def _approval_reply_from_tool_content(content: str) -> str:
    marker = "Tell the user: "
    if marker in content:
        return content.split(marker, 1)[-1].strip()
    return content.strip()


MSG_SEND_EDIT_DENIED = (
    "Only the person who started this send can change the draft. "
    "I did not update the pending approval."
)

MSG_SEND_APPROVAL_OWNER_ONLY = (
    "Only the person who started this send can approve it. "
    "I did not send anything."
)


async def redraft_pending_send_from_edit(
    user_text: str,
    *,
    pending: Any,
    approval_gate: Any,
    chat_id: str,
    acting_user_id: str,
) -> str | None:
    """Re-run send_outbound_message with new body when the user edits a draft."""
    from hearth_nb.approvals import (
        ImpactTag,
        _tool_args_from_payload,
        acting_user_may_change_pending_send,
        parse_confirmation,
    )
    from hearth_nb.send.flags import nb_send_enabled
    from hearth_nb.send.routing import parse_send_edit_phrase
    from hearth_nb.tools.outbound_send import SendOutboundMessageTool
    from hearth_nb.tools.registry import wrap_tool

    if pending.action_type != "send_outbound_message":
        return None
    if not nb_send_enabled():
        return None
    if parse_confirmation(user_text) is not None:
        return None
    new_text = parse_send_edit_phrase(user_text)
    if new_text is None:
        return None
    if not acting_user_may_change_pending_send(pending, acting_user_id):
        return MSG_SEND_EDIT_DENIED
    args = dict(_tool_args_from_payload(pending.payload))
    if not str(args.get("recipient") or "").strip():
        return None
    args["text"] = new_text
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=approval_gate,
        chat_id=chat_id,
        impact=ImpactTag.OUTBOUND,
    )
    out = await wrapped.execute(**args)
    return _approval_reply_from_tool_content(str(out))


async def apply_send_turn_before_agent(
    user_text: str,
    *,
    turn_route: Any,
    registry: ToolRegistry | None,
    state: TurnIntegrityState,
    tracing_hook: TracingHook,
) -> SendTurnSetup:
    from hearth_nb.send.flags import nb_send_enabled
    from hearth_nb.send.routing import parse_user_send_phrase

    if not nb_send_enabled():
        return SendTurnSetup()
    if turn_route.turn_intent != TurnIntent.GATED_SEND:
        return SendTurnSetup()
    if registry is None or "send_outbound_message" not in registry.tool_names:
        return SendTurnSetup()
    req = parse_user_send_phrase(user_text)
    if req is None:
        return SendTurnSetup()
    tool = registry.get("send_outbound_message")
    out = await tool.execute(
        recipient=req.recipient,
        channel=req.channel,
        text=req.text,
        subject=req.subject,
    )
    content = str(out)
    from hearth_nb.action_verify import classify_tool_result

    state.tool_results.append(
        classify_tool_result(
            "send_outbound_message",
            content,
            outcome="success" if "APPROVAL_REQUIRED" in content else "error",
            source="deterministic_send",
        )
    )
    from hearth_nb.send.privacy import hash_recipient

    tracing_hook.tools_invoked.append("send_outbound_message")
    status = "approval_required" if "APPROVAL_REQUIRED" in content else "completed"
    tracing_hook.record_deterministic_tool(
        "send_outbound_message",
        status=status,
        channel=req.channel,
        recipient_hash=hash_recipient(req.recipient),
        text_len=len(req.text),
    )
    if "APPROVAL_REQUIRED" in content:
        return SendTurnSetup(early_reply=_approval_reply_from_tool_content(content))
    return SendTurnSetup(early_reply=content)