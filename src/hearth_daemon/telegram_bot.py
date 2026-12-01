"""Telegram channel adapter re-exports (M6 channel hub)."""

from hearth_daemon.channels.telegram_adapter import (
    TelegramAdapter,
    build_telegram_adapter,
)

build_telegram_app = build_telegram_adapter

__all__ = ["TelegramAdapter", "build_telegram_adapter", "build_telegram_app"]