"""Start/stop the real Hearth daemon stack against fake Telegram + Ollama."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from hearth_daemon.agent import build_agent
from hearth_daemon.approvals import ApprovalGate, register_default_executors
from hearth_daemon.channels.hub import build_channel_hub
from hearth_daemon.config import Settings
from hearth_daemon.memory import MemoryStore
from hearth_daemon.ollama_client import check_ollama
from hearth_daemon.session import ConversationService
from hearth_daemon.secret_redaction import redact_secrets
from hearth_daemon.skills.registry import SkillRegistry


class _ListLogHandler(logging.Handler):
    def __init__(self, sink: list[str]) -> None:
        super().__init__()
        self._sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        self._sink.append(redact_secrets(record.getMessage()))


@asynccontextmanager
async def running_daemon(
    settings: Settings,
) -> AsyncIterator[tuple[asyncio.Event, list[str], MemoryStore]]:
    """Mirror ``__main__._async_main`` channel path without signal handling."""
    log_lines: list[str] = []
    handler = _ListLogHandler(log_lines)
    logging.getLogger().addHandler(handler)

    await check_ollama(settings)
    memory = MemoryStore(settings.sqlite_path())
    skills = SkillRegistry(memory, settings.skills_dir())
    approvals = ApprovalGate(memory)
    register_default_executors(approvals, skill_registry=skills)
    agent = build_agent(settings)
    conversation = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=skills,
        agent=agent,
        settings=settings,
    )
    hub = build_channel_hub(settings, conversation)
    stop_event = asyncio.Event()
    run_task = asyncio.create_task(hub.run_until_stopped(stop_event))
    try:
        await asyncio.sleep(0.3)
        yield stop_event, log_lines, memory
    finally:
        stop_event.set()
        try:
            await asyncio.wait_for(run_task, timeout=30.0)
        except asyncio.TimeoutError:
            run_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await run_task
        memory.close()
        logging.getLogger().removeHandler(handler)