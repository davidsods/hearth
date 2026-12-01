"""Channel hub — start/stop all enabled messaging adapters."""

from __future__ import annotations

import asyncio
import logging

from hearth_daemon.channels.base import ChannelAdapter
from hearth_daemon.channels.imessage_adapter import build_imessage_adapter
from hearth_daemon.channels.telegram_adapter import build_telegram_adapter
from hearth_daemon.channels.whatsapp_adapter import build_whatsapp_adapter
from hearth_daemon.config import MissingConfigError, Settings
from hearth_daemon.session import ConversationService

logger = logging.getLogger(__name__)


def thread_id_for(channel: str, sender_id: str) -> str:
    """
    SQLite thread key for memory + approvals.

    Telegram keeps bare numeric ids for backward compatibility with M1–M5 data.
    iMessage and WhatsApp use explicit prefixes.
    """
    if channel == "telegram":
        return str(sender_id)
    return f"{channel}:{sender_id}"


class ChannelHub:
    """Supervise one or more channel adapters against a single ConversationService."""

    def __init__(self, adapters: list[ChannelAdapter]) -> None:
        self._adapters = adapters

    @property
    def adapter_names(self) -> list[str]:
        return [a.name for a in self._adapters]

    async def start_all(self) -> None:
        for adapter in self._adapters:
            logger.info("Starting channel adapter: %s", adapter.name)
            await adapter.start()

    async def stop_all(self) -> None:
        for adapter in reversed(self._adapters):
            logger.info("Stopping channel adapter: %s", adapter.name)
            await adapter.stop()

    async def run_until_stopped(self, stop_event: asyncio.Event) -> None:
        await self.start_all()
        try:
            await stop_event.wait()
        finally:
            await self.stop_all()


def build_channel_hub(
    settings: Settings, conversation: ConversationService
) -> ChannelHub:
    """Instantiate every adapter whose enable flag and credentials are satisfied."""
    adapters: list[ChannelAdapter] = []

    if settings.channel_telegram_enabled:
        adapters.append(build_telegram_adapter(settings, conversation))

    if settings.channel_imessage_enabled:
        adapters.append(build_imessage_adapter(settings, conversation))

    if settings.channel_whatsapp_enabled:
        adapters.append(build_whatsapp_adapter(settings, conversation))

    if not adapters:
        raise MissingConfigError(
            "No messaging channels are enabled. Enable at least one of "
            "HEARTH_CHANNEL_TELEGRAM_ENABLED, HEARTH_CHANNEL_IMESSAGE_ENABLED, or "
            "HEARTH_CHANNEL_WHATSAPP_ENABLED and supply that channel's credentials."
        )

    return ChannelHub(adapters)