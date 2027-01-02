"""Inactive iMessage adapter for a trusted transport's inbound envelopes."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from hearth_nb.app import HearthSettings, chat
from hearth_nb.approvals import ApprovalReshow
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.shortcut_reply import outbound_reply_shows_pending_confirm

IMESSAGE_CHANNEL = "imessage"


@dataclass(frozen=True)
class IMessageEnvelope:
    sender_handle: str
    text: str
    is_group: bool = False
    is_from_me: bool = False


async def receive_imessage(
    envelope: IMessageEnvelope,
    *,
    settings: HearthSettings,
    send_reply: Callable[[str, str], Awaitable[None]],
    allowed_handles: frozenset[str] | None = None,
) -> None:
    """Pass an allowlisted one-to-one turn to chat and reply to its sender."""
    sender = envelope.sender_handle
    if (
        envelope.is_group
        or envelope.is_from_me
        or not sender.strip()
        or not allowed_handles
        or sender not in allowed_handles
    ):
        return

    chat_id = f"{IMESSAGE_CHANNEL}:{sender}"
    gate = approval_gate_for(settings)
    reply = await chat(
        envelope.text,
        settings=settings,
        approval_gate=gate,
        chat_id=chat_id,
        user_id=sender,
        trace_channel=IMESSAGE_CHANNEL,
    )
    # Approval previews need a separate delivery and confirmation flow.
    if isinstance(reply, ApprovalReshow) or outbound_reply_shows_pending_confirm(gate, chat_id, reply):
        reply = "Approval previews are unavailable in iMessage. I did not run the action."
    if reply.strip():
        await send_reply(sender, reply)
