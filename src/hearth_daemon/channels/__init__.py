"""Messaging channel adapters (Telegram, iMessage, WhatsApp) behind one hub."""

from hearth_daemon.channels.base import ChannelAdapter, InboundMessage
from hearth_daemon.channels.hub import ChannelHub, thread_id_for
from hearth_daemon.channels.telegram_adapter import build_telegram_adapter

__all__ = [
    "ChannelAdapter",
    "ChannelHub",
    "InboundMessage",
    "build_telegram_adapter",
    "thread_id_for",
]