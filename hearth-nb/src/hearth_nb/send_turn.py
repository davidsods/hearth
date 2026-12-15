"""Deterministic outbound send before the model (HEA-53 fixed code path)."""

from __future__ import annotations

import re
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

_SEND_TENTATIVE_YES = re.compile(r"^\s*yes\s*\?\s*$", re.IGNORECASE)


def parse_send_outbound_confirmation(text: str) -> bool | None:
    """Outbound send only: tentative ``yes?`` is not an approval."""
    if _SEND_TENTATIVE_YES.match(text.strip()):
        return None
    from hearth_nb.approvals import parse_confirmation

    return parse_confirmation(text)


def stale_send_confirm_reask(
    gate: Any,
    *,
    chat_id: str,
    user_text: str,
    reply_target_text: str | None,
    pending: Any,
) -> str | None:
    """When a confirm targets a superseded prompt, return the current confirm copy."""
    from hearth_nb.approval_prompt import format_gate_approval_prompt
    from hearth_nb.approvals import parse_bound_confirmation
    from hearth_nb.shortcut_reply import outbound_reply_shows_pending_confirm

    if _SEND_TENTATIVE_YES.match(user_text.strip()):
        return format_gate_approval_prompt(pending)
    bound = parse_bound_confirmation(user_text)
    if bound is not None and bound[1] is not None:
        return None
    if parse_send_outbound_confirmation(user_text) is None:
        return None
    if reply_target_text and not outbound_reply_shows_pending_confirm(
        gate, str(chat_id), reply_target_text
    ):
        return format_gate_approval_prompt(pending)
    return None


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