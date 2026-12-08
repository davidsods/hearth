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
from typing import Any

logger = logging.getLogger(__name__)

HEARTH_NB_PROGRESS_ENABLED_ENV = "HEARTH_NB_PROGRESS_ENABLED"
TYPING_REFRESH_SECONDS = 4.0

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
    "propose_skill": "Working on a skill...",
    "list_skills": "Working on a skill...",
    "invoke_skill": "Running a skill...",
    "send_outbound_message": "Preparing a message...",
}


def nb_telegram_progress_enabled() -> bool:
    raw = (os.environ.get(HEARTH_NB_PROGRESS_ENABLED_ENV) or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def safe_tool_status_line(tool_name: str) -> str:
    """Fixed-status copy only; never reflects arguments, URLs, or user content."""
    name = str(tool_name or "").strip()
    if not name:
        return "Working..."
    if name.startswith("mcp_"):
        return "Using an integration..."
    return _STATUS_BY_TOOL.get(name, "Working...")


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
        self._status_message_id: int | None = None
        self._closed = False

    def _bot(self) -> Any | None:
        app = getattr(self._channel, "_app", None)
        if app is None:
            return None
        return getattr(app, "bot", None)

    async def start(self) -> None:
        if self._closed:
            return
        self._start_typing()

    async def finish(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop_typing()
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