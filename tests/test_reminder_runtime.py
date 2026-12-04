"""Runtime wiring smoke tests (no HEA-48 store on disk)."""

from __future__ import annotations

import pytest

from hearth_daemon.channels.hub import ChannelHub
from hearth_daemon.config import Settings
from hearth_daemon.memory import MemoryStore
from hearth_daemon.reminders import runtime as reminder_runtime


@pytest.mark.asyncio
async def test_start_without_store_is_noop(tmp_path) -> None:
    settings = Settings(
        HEARTH_DATA_DIR=str(tmp_path),
        HEARTH_CHANNEL_TELEGRAM_ENABLED=False,
    )
    memory = MemoryStore(tmp_path / "hearth.db")
    hub = ChannelHub([])
    sched = await reminder_runtime.start_reminder_scheduler(
        settings=settings, memory=memory, hub=hub
    )
    assert sched is None
    await reminder_runtime.stop_reminder_scheduler()
    memory.close()