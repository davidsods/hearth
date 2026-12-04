"""Daemon lifecycle hooks for the reminder scheduler."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from hearth_daemon.reminders.scheduler import (
    QuietHours,
    ReminderScheduler,
    SettingsTelegramAllowlist,
    quiet_hours_from_preferences,
)

if TYPE_CHECKING:
    from hearth_daemon.channels.hub import ChannelHub
    from hearth_daemon.config import Settings
    from hearth_daemon.memory import MemoryStore

logger = logging.getLogger(__name__)

_scheduler: ReminderScheduler | None = None


def _build_reminder_store(settings: Settings):
    try:
        from hearth_daemon.reminders.store import SQLiteReminderStore
    except ImportError:
        logger.info(
            "Reminder store module not present (HEA-48); proactive reminders are disabled."
        )
        return None
    return SQLiteReminderStore(settings.sqlite_path())


def _telegram_adapter(hub: ChannelHub):
    for adapter in hub._adapters:
        if adapter.name == "telegram":
            return adapter
    return None


def _build_sender(hub: ChannelHub):
    class _HubSender:
        async def send(self, chat_id: str, text: str) -> int | str:
            adapter = _telegram_adapter(hub)
            if adapter is None:
                raise RuntimeError("Telegram adapter required for reminder delivery")
            await adapter.send_text(chat_id, text)
            return chat_id

    return _HubSender()


def _quiet_hours_for(settings: Settings, memory: MemoryStore) -> QuietHours | None:
    start = memory.get_preference("quiet_hours_start")
    end = memory.get_preference("quiet_hours_end")
    tz_pref = memory.get_preference("quiet_hours_timezone")
    ignore = memory.get_preference("reminders_ignore_quiet_hours")
    return quiet_hours_from_preferences(
        start=start.value if start else None,
        end=end.value if end else None,
        tz_name=tz_pref.value if tz_pref else None,
        ignore_quiet=bool(ignore and ignore.value.lower() in {"1", "true", "yes"}),
    )


async def start_reminder_scheduler(
    *,
    settings: Settings,
    memory: MemoryStore,
    hub: ChannelHub,
) -> ReminderScheduler | None:
    """
    Construct and start the in-memory APScheduler reminder runtime.

    Integration once HEA-48 lands:
    - ``_build_reminder_store(settings)`` → ``ReminderStore(settings.sqlite_path())``
    - ``_build_sender(hub)`` → Telegram ``send_text`` via ``hub.telegram``
    - ``memory`` → ``append_message`` for assistant rows in ``hearth.db``
    - ``SettingsTelegramAllowlist`` → ``settings.telegram_allowed_chat_ids`` and
      ``settings.telegram_allow_unrestricted``
    """
    global _scheduler
    if not settings.reminders_enabled:
        return None
    if not settings.channel_telegram_enabled:
        return None

    store = _build_reminder_store(settings)
    if store is None:
        return None

    allowlist = SettingsTelegramAllowlist(
        allowed_chat_ids=list(settings.telegram_allowed_chat_ids),
        allow_unrestricted=settings.telegram_allow_unrestricted,
    )
    scheduler = ReminderScheduler(
        store=store,
        sender=_build_sender(hub),
        memory=memory,
        allowlist=allowlist,
        quiet_hours=_quiet_hours_for(settings, memory),
    )
    await scheduler.start()
    _scheduler = scheduler
    logger.info("Reminder scheduler started (jobs rebuilt from hearth.db).")
    return scheduler


async def stop_reminder_scheduler() -> None:
    global _scheduler
    if _scheduler is None:
        return
    await _scheduler.shutdown()
    _scheduler = None
    logger.info("Reminder scheduler stopped.")


def active_reminder_scheduler() -> ReminderScheduler | None:
    return _scheduler


async def maybe_handle_reminder_reply(chat_id: str, text: str) -> bool:
    """Route snooze/complete replies when a scheduler is active."""
    if _scheduler is None:
        return False
    return await _scheduler.handle_reply(chat_id, text)