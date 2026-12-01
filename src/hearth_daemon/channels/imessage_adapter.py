"""iMessage adapter — macOS-native scaffold with JSONL inbox + AppleScript out."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from hearth_daemon import PRODUCT_NAME
from hearth_daemon.channels.base import ChannelAdapter, InboundMessage
from hearth_daemon.channels import imessage_macos
from hearth_daemon.config import Settings
from hearth_daemon.session import ConversationService

logger = logging.getLogger(__name__)


class IMessageAdapter(ChannelAdapter):
    name = "imessage"

    def __init__(self, settings: Settings, conversation: ConversationService) -> None:
        super().__init__(settings, conversation)
        self._inbox_path = Path(settings.imessage_inbox_path)
        self._poll_seconds = settings.imessage_poll_seconds
        self._stop_event: asyncio.Event | None = None
        self._poll_task: asyncio.Task[None] | None = None
        self._line_cursor = 0
        self._inject_queue: asyncio.Queue[InboundMessage] | None = None

    def _sender_allowed(self, message: InboundMessage) -> bool:
        allowed = self.settings.imessage_allowed_handles
        if allowed:
            normalized = message.sender_id.strip().lower()
            return normalized in {h.strip().lower() for h in allowed}
        return self.settings.imessage_allow_unrestricted

    def _deny_message(self, channel: str) -> str:
        return (
            f"{PRODUCT_NAME} is not enabled for this iMessage sender. "
            "Add the handle to HEARTH_IMESSAGE_ALLOWED_HANDLES (deny-by-default)."
        )

    async def start(self) -> None:
        self._stop_event = asyncio.Event()
        self._inject_queue = asyncio.Queue()
        if not imessage_macos.is_macos():
            logger.warning(
                "iMessage adapter running in scaffold mode (not macOS). "
                "Use inject_inbound() in tests; production requires a Mac."
            )
        else:
            logger.info(
                "iMessage adapter watching inbox %s (poll=%ss). "
                "Pair with HearthApp/IMessageBridge.swift for native ingest.",
                self._inbox_path,
            )
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._poll_task is not None:
            await self._poll_task
            self._poll_task = None

    async def inject_inbound(self, message: InboundMessage) -> None:
        """Test/dev hook to push messages without the Mac inbox file."""
        assert self._inject_queue is not None
        await self._inject_queue.put(message)

    async def _poll_loop(self) -> None:
        assert self._stop_event is not None
        assert self._inject_queue is not None
        while not self._stop_event.is_set():
            # Test / dev inject queue
            try:
                inbound = self._inject_queue.get_nowait()
                await self.handle_inbound(inbound)
            except asyncio.QueueEmpty:
                pass

            if imessage_macos.is_macos():
                messages, self._line_cursor = imessage_macos.read_inbox_jsonl(
                    self._inbox_path,
                    after_line=self._line_cursor,
                )
                for item in messages:
                    inbound = InboundMessage(
                        channel="imessage",
                        sender_id=item["sender_id"],
                        text=item["text"],
                        display_name=item.get("display_name") or None,
                    )
                    await self.handle_inbound(inbound)

            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self._poll_seconds,
                )
            except asyncio.TimeoutError:
                continue

    async def send_text(self, sender_id: str, text: str) -> None:
        if imessage_macos.is_macos():
            ok = await asyncio.to_thread(
                imessage_macos.send_imessage_applescript, sender_id, text
            )
            if not ok:
                logger.error(
                    "Failed to send iMessage to %s — check Automation permission.",
                    sender_id,
                )
        else:
            logger.info(
                "(scaffold) iMessage reply to %s: %s",
                sender_id,
                text[:80],
            )


def build_imessage_adapter(
    settings: Settings, conversation: ConversationService
) -> IMessageAdapter:
    settings.require_imessage_enabled_config()
    return IMessageAdapter(settings, conversation)