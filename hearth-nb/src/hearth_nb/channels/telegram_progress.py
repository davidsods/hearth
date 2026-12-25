"""Telegram typing + safe tool status lines during nb turns (HEA-108).

Uses python-telegram-bot ``send_chat_action`` (via nanobot's Telegram channel bot),
same ~4s refresh as ``nanobot.channels.telegram.runtime.TelegramChannel._typing_loop``.
We do not use nanobot's ``AgentProgressHook`` / ``format_tool_hints``: those embed
tool arguments and URLs, which Hearth's sanitizer must never surface in chat.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import os
import re
from typing import Any

from hearth_nb.channels.telegram_pairing import pairing_allows

logger = logging.getLogger(__name__)

HEARTH_NB_PROGRESS_ENABLED_ENV = "HEARTH_NB_PROGRESS_ENABLED"
TYPING_REFRESH_SECONDS = 4.0
STATUS_DELAY_SECONDS = 3.0

_STATUS_BY_TOOL: dict[str, str] = {
    "search_web": "Searching the web...",
    "research_web_page": "Reading a web page...",
    "search_local_files": "Searching local files...",
    "save_preference": "Saving a preference...",
    "list_preferences": "Looking up preferences...",
    "add_reminder": "Working on a reminder...",
    "list_reminders": "Working on a reminder...",
    "update_reminder": "Working on a reminder...",
    "cancel_reminder": "Working on a reminder...",
    "complete_reminder": "Working on a reminder...",
    "snooze_reminder": "Working on a reminder...",
    "propose_skill": "Working on a skill...",
    "list_skills": "Working on a skill...",
    "invoke_skill": "Running a skill...",
    "send_outbound_message": "Preparing a message...",
}


def nb_telegram_progress_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_PROGRESS_ENABLED_ENV)


def safe_tool_status_line(tool_name: str) -> str:
    """Fixed-status copy only; never reflects arguments, URLs, or user content."""
    name = str(tool_name or "").strip()
    if not name:
        return "Working..."
    if name.startswith("mcp_"):
        return "Using an integration..."
    return _STATUS_BY_TOOL.get(name, "Working...")


def is_progress_status_line(text: str) -> bool:
    """Recognize the standalone status copy sent by this channel."""
    return (
        text in _STATUS_BY_TOOL.values()
        or text in {safe_tool_status_line(""), safe_tool_status_line("mcp_"), "Researching..."}
        or re.fullmatch(r"Searching [0-9]+ of [0-9]+", text) is not None
    )


class TelegramTurnProgress:
    """Per-turn typing refresh and optional single status message for tool steps."""

    def __init__(
        self,
        channel: Any,
        chat_id: str,
        *,
        typing_refresh_seconds: float = TYPING_REFRESH_SECONDS,
    ) -> None:
        self._channel = channel
        self._chat_id = str(chat_id)
        self._typing_refresh_seconds = typing_refresh_seconds
        self._typing_task: asyncio.Task[None] | None = None
        self._status_task: asyncio.Task[None] | None = None
        self._status_delay_elapsed = False
        self._pending_tool_name: str | None = None
        self._status_lock = asyncio.Lock()
        self._status_message_id: int | None = None
        self._closed = False

    def _bot(self) -> Any | None:
        app = getattr(self._channel, "_app", None)
        if app is None or not pairing_allows(self._channel, self._chat_id):
            return None
        return getattr(app, "bot", None)

    async def start(self) -> None:
        if self._closed:
            return
        self._start_typing()
        if self._status_task is None:
            deadline = asyncio.get_running_loop().time() + STATUS_DELAY_SECONDS
            self._status_task = asyncio.create_task(self._show_status_after_delay(deadline))

    async def finish(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop_typing()
        if self._status_task is not None:
            if self._status_delay_elapsed:
                # Let an in-flight send return its message ID so we can delete it.
                await self._status_task
            else:
                self._status_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._status_task
        async with self._status_lock:
            await self._clear_status_message()

    def _start_typing(self) -> None:
        self._stop_typing()
        self._typing_task = asyncio.create_task(
            self._typing_loop(),
            name=f"hearth-nb-telegram-typing-{self._chat_id}",
        )

    def _stop_typing(self) -> None:
        task = self._typing_task
        self._typing_task = None
        if task is not None and not task.done():
            task.cancel()

    async def _typing_loop(self) -> None:
        try:
            while not self._closed:
                await self._send_typing_once()
                await asyncio.sleep(self._typing_refresh_seconds)
        except asyncio.CancelledError:
            return

    async def _send_typing_once(self) -> None:
        bot = self._bot()
        if bot is None:
            return
        try:
            chat_id = int(self._chat_id)
        except ValueError:
            return
        try:
            await bot.send_chat_action(chat_id=chat_id, action="typing")
        except Exception:
            logger.debug("telegram typing action failed chat_id=%s", self._chat_id, exc_info=True)

    async def on_research_status(self, label: str) -> None:
        """Fixed research progress text (no URLs or user content)."""
        if self._closed:
            return
        text = (label or "Researching...").strip()
        if not text:
            text = "Researching..."
        bot = self._bot()
        if bot is None:
            return
        try:
            chat_id = int(self._chat_id)
        except ValueError:
            return
        try:
            if self._status_message_id is None:
                sent = await bot.send_message(chat_id=chat_id, text=text)
                message_id = getattr(sent, "message_id", None)
                if message_id is not None:
                    self._status_message_id = int(message_id)
                return
            await bot.edit_message_text(
                text=text,
                chat_id=chat_id,
                message_id=self._status_message_id,
            )
        except Exception:
            logger.debug(
                "telegram research progress update failed chat_id=%s",
                self._chat_id,
                exc_info=True,
            )

    async def on_tool_start(self, tool_name: str) -> None:
        if self._closed:
            return
        if not self._status_delay_elapsed:
            self._pending_tool_name = tool_name
            return
        await self._update_status(tool_name)

    async def _show_status_after_delay(self, deadline: float) -> None:
        await asyncio.sleep(max(0.0, deadline - asyncio.get_running_loop().time()))
        self._status_delay_elapsed = True
        if self._pending_tool_name is not None:
            await self._update_status(self._pending_tool_name)

    async def _update_status(self, tool_name: str) -> None:
        async with self._status_lock:
            if not self._closed:
                await self._send_status(tool_name)

    async def _send_status(self, tool_name: str) -> None:
        text = safe_tool_status_line(tool_name)
        bot = self._bot()
        if bot is None:
            return
        try:
            chat_id = int(self._chat_id)
        except ValueError:
            return
        try:
            if self._status_message_id is None:
                sent = await bot.send_message(chat_id=chat_id, text=text)
                message_id = getattr(sent, "message_id", None)
                if message_id is not None:
                    self._status_message_id = int(message_id)
                return
            await bot.edit_message_text(
                text=text,
                chat_id=chat_id,
                message_id=self._status_message_id,
            )
        except Exception:
            logger.debug(
                "telegram progress status update failed chat_id=%s tool=%s",
                self._chat_id,
                tool_name,
                exc_info=True,
            )

    async def _clear_status_message(self) -> None:
        bot = self._bot()
        message_id = self._status_message_id
        self._status_message_id = None
        if bot is None or message_id is None:
            return
        try:
            chat_id = int(self._chat_id)
        except ValueError:
            return
        with contextlib.suppress(Exception):
            await bot.delete_message(chat_id=chat_id, message_id=message_id)


_TURN_PROGRESS: contextvars.ContextVar[TelegramTurnProgress | None] = contextvars.ContextVar(
    "hearth_nb_telegram_turn_progress",
    default=None,
)


def bind_telegram_turn_progress(
    progress: TelegramTurnProgress | None,
) -> contextvars.Token[TelegramTurnProgress | None]:
    """Channel-side turn scope; does not touch model prompts or agent hooks."""
    return _TURN_PROGRESS.set(progress)


def reset_telegram_turn_progress(token: contextvars.Token[TelegramTurnProgress | None]) -> None:
    _TURN_PROGRESS.reset(token)


def current_telegram_turn_progress() -> TelegramTurnProgress | None:
    return _TURN_PROGRESS.get()


async def notify_telegram_tool_start(tool_name: str) -> None:
    progress = current_telegram_turn_progress()
    if progress is not None:
        await progress.on_tool_start(tool_name)
