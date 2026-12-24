"""Deterministic outbound send before the model (HEA-53 fixed code path)."""

from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from hearth_nb.intent_router import TurnIntent

if TYPE_CHECKING:
    from pathlib import Path

    from nanobot.agent.tools.registry import ToolRegistry

    from hearth_nb.approvals import PendingAction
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


_MEDIA_CAPTION_TURN: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "hearth_nb_media_caption_turn", default=False
)


@contextlib.contextmanager
def media_caption_turn() -> Iterator[None]:
    """Prevent media captions and forwarded Telegram text from changing approvals."""
    token = _MEDIA_CAPTION_TURN.set(True)
    try:
        yield
    finally:
        _MEDIA_CAPTION_TURN.reset(token)


def in_media_caption_turn() -> bool:
    return _MEDIA_CAPTION_TURN.get()


def parse_send_outbound_confirmation(text: str) -> bool | None:
    """Reject tentative confirmations for outbound sends."""
    if text.rstrip().endswith("?"):
        return None
    from hearth_nb.approvals import parse_confirmation

    return parse_confirmation(text)


def stale_send_confirm_reask(
    *,
    user_text: str,
    pending: PendingAction,
    message_id: int | None = None,
    reply_to_message_id: int | None = None,
    is_callback: bool = False,
) -> str | None:
    """Require Telegram approval to follow delivery and target the current draft."""
    from hearth_nb.approvals import _shortcut_confirm_reply, parse_bound_confirmation

    bound = parse_bound_confirmation(user_text)
    if bound is None:
        return None
    approved, bound_id = bound
    if bound_id is None and parse_send_outbound_confirmation(user_text) is None:
        return _shortcut_confirm_reply(pending)
    if is_callback:
        if reply_to_message_id not in pending.payload.get("send_confirm_message_ids", ()):
            return _shortcut_confirm_reply(pending)
        return None
    if not approved:
        return None
    if reply_to_message_id is not None:
        if reply_to_message_id not in pending.payload.get("send_confirm_message_ids", ()):
            return _shortcut_confirm_reply(pending)
    delivered_id = pending.payload.get("send_confirm_delivered_message_id")
    if (
        not isinstance(message_id, int)
        or not isinstance(delivered_id, int)
        or message_id <= delivered_id
    ):
        return _shortcut_confirm_reply(pending)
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

    if in_media_caption_turn() or not acting_user_id or pending.action_type != "send_outbound_message":
        return None
    if not nb_send_enabled() and not pending.payload.get("contact_draft_name"):
        return None
    if parse_confirmation(user_text) is not None:
        return None
    new_text = parse_send_edit_phrase(user_text)
    if new_text is None:
        return None
    if not acting_user_may_change_pending_send(pending, acting_user_id):
        return MSG_SEND_EDIT_DENIED
    args = dict(_tool_args_from_payload(pending.payload))
    if "mail_draft" in args:
        return "Edit the draft in Mail, then ask me to send it again."
    if not str(args.get("recipient") or "").strip():
        return None
    args["text"] = new_text
    if contact_name := args.get("contact_draft_name"):
        from hearth_nb.send.contact_draft import request_contact_send, safe_draft_text
        from hearth_nb.send.schema import SendValidationError, parse_send_request

        # Deny exactly the old draft before making the replacement available.
        if not approval_gate.cancel_contact_draft(chat_id, pending.action_id, acting_user_id):
            return "The draft changed. Please review the current draft."
        if not safe_draft_text(new_text):
            return "Please remove any credentials or control characters from the draft."
        try:
            req = parse_send_request(**{key: args.get(key) for key in ("recipient", "channel", "text", "subject")})
        except SendValidationError as exc:
            return exc.user_message
        return await request_contact_send(req, contact_name, approval_gate, chat_id, acting_user_id)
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
    chat_id: str | None = None,
    data_dir: Path | None = None,
) -> SendTurnSetup:
    from hearth_nb.send.flags import nb_send_enabled
    from hearth_nb.send.routing import parse_user_send_phrase, user_message_requests_draft_send

    if not nb_send_enabled():
        return SendTurnSetup()
    draft_send = user_message_requests_draft_send(user_text)
    if turn_route.turn_intent != TurnIntent.GATED_SEND and not draft_send:
        return SendTurnSetup()
    if registry is None or "send_outbound_message" not in registry.tool_names:
        return SendTurnSetup()

    draft_args = {}
    if draft_send:
        from hearth_nb.egress_policy import to_thread_with_context
        from hearth_nb.mail.drafts import active_draft_for_chat
        from hearth_nb.tools.outbound_send import read_draft_for_send

        if chat_id is None or data_dir is None:
            return SendTurnSetup(early_reply="There's no draft to send.")
        draft_id = await to_thread_with_context(active_draft_for_chat, chat_id, data_dir)
        if not draft_id or (draft := await to_thread_with_context(read_draft_for_send, draft_id)) is None:
            return SendTurnSetup(early_reply="There's no draft to send.")
        req, draft_args["mail_draft"] = draft
    elif (req := parse_user_send_phrase(user_text)) is None:
        return SendTurnSetup()
    tool = registry.get("send_outbound_message")
    out = await tool.execute(
        recipient=req.recipient,
        channel=req.channel,
        text=req.text,
        subject=req.subject,
        **draft_args,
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
        reply = _approval_reply_from_tool_content(content)
        if draft_send:
            # The send backend creates an outgoing message from the approved fields.
            reply += "\n\nApproval will send a new email using the details above."
        return SendTurnSetup(early_reply=reply)
    return SendTurnSetup(early_reply=content)
