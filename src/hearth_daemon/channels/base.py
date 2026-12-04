"""Shared channel types and adapter protocol."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from hearth_daemon.config import Settings
from hearth_daemon.documents.types import InboundDocument
from hearth_daemon.session import ConversationService

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class InboundMessage:
    """Normalized inbound user message from any channel."""

    channel: str
    """Logical channel name: telegram | imessage | whatsapp."""

    sender_id: str
    """Channel-native sender identifier (chat id, handle, WA id)."""

    text: str
    display_name: str | None = None
    raw: dict[str, Any] | None = None
    document: InboundDocument | None = None


class ChannelAdapter(ABC):
    """Long-lived adapter that receives messages and sends replies."""

    name: str

    def __init__(self, settings: Settings, conversation: ConversationService) -> None:
        self.settings = settings
        self.conversation = conversation

    @abstractmethod
    async def start(self) -> None:
        """Connect listeners / polling loops."""

    @abstractmethod
    async def stop(self) -> None:
        """Release resources."""

    @abstractmethod
    async def send_text(self, sender_id: str, text: str) -> None:
        """Deliver an assistant reply on this channel."""

    async def handle_inbound(self, message: InboundMessage) -> None:
        """Route one inbound message through the shared conversation service."""
        from hearth_daemon.channels.hub import thread_id_for

        thread_id = thread_id_for(message.channel, message.sender_id)
        if not self._sender_allowed(message):
            logger.warning(
                "Ignoring unauthorized %s sender_id=%s",
                message.channel,
                message.sender_id,
            )
            await self._on_unauthorized_sender(message)
            return

        text = message.text.strip()
        if message.document is not None and not text:
            text = "Please summarize this document."
        if not text:
            return

        logger.info(
            "Inbound %s sender=%s chars=%d",
            message.channel,
            message.sender_id,
            len(text),
        )

        from hearth_daemon.tracing import trace_event

        with self.conversation.turn_trace(
            chat_id=thread_id, user_text=text, channel=message.channel, source="daemon"
        ) as tt:
            try:
                if message.document is None:
                    result = await self.conversation.handle_turn(thread_id, text)
                else:
                    result = await self.conversation.handle_turn(
                        thread_id, text, inbound_document=message.document
                    )
            except Exception as exc:
                logger.exception(
                    "Agent failed for %s sender_id=%s", message.channel, message.sender_id
                )
                tt.status = "error"
                tt.error = f"{type(exc).__name__}: {exc}"
                fallback = (
                    "Hearth hit an error talking to the local model. "
                    "Check that Ollama is running and the configured model is pulled."
                )
                tt.final_reply = fallback
                await self.send_text(message.sender_id, fallback)
                return

            try:
                await self.send_text(message.sender_id, result.reply or "(empty reply)")
            except Exception as exc:
                trace_event("reply.send_failed", error=f"{type(exc).__name__}: {exc}")
                tt.status = "send_failed"
                raise
            trace_event("reply.sent", chars=len(result.reply or ""))

    @abstractmethod
    def _sender_allowed(self, message: InboundMessage) -> bool:
        """Deny-by-default policy per channel."""

    async def _on_unauthorized_sender(self, message: InboundMessage) -> None:
        """Default: tell the sender they are not on the allowlist."""
        await self.send_text(message.sender_id, self._deny_message(message.channel))

    def _deny_message(self, channel: str) -> str:
        return (
            f"Hearth is not enabled for this {channel} sender. "
            "Ask the owner to add you to the channel allowlist (see .env.example)."
        )