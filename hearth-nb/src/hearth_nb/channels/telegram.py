"""Telegram on nanobot's channel, with Hearth's turn pipeline behind the bus.

The bot token is read at runtime from the nb-test vault or ``~/.hearth/test-bot.env``
and kept on the in-memory ``TelegramConfig`` only. This module never writes
``~/.nanobot`` (nanobot's home is the hearth data dir) and never starts pairing
or the WebUI connect flow.

Allow rules match ``hearth_daemon.config.Settings.telegram_chat_allowed``:
a non-empty ``HEARTH_TELEGRAM_ALLOWED_CHAT_IDS`` is the only accept list;
an empty list denies every chat unless ``HEARTH_TELEGRAM_ALLOW_UNRESTRICTED``
is true. Denied chats are dropped with no reply.

Run explicitly (not from the menu-bar app)::

    HEARTH_OLLAMA_BASE_URL=http://127.0.0.1:11434/v1 \\
    HEARTH_DATA_DIR=$HOME/.hearth/nb-test \\
    HEARTH_TELEGRAM_ALLOWED_CHAT_IDS=<chat id> \\
    python -m hearth_nb telegram
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
from collections.abc import Sequence

from nanobot.bus.events import InboundMessage, OutboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.channels.telegram.runtime import TelegramChannel, TelegramConfig

from hearth_nb.app import HearthSettings, bootstrap_hearth_nb, chat, load_settings
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.test_bot_token import require_test_bot_token
from hearth_nb import tracing as trace_db

logger = logging.getLogger(__name__)

_NOISY_HTTP_LOGGERS = ("httpx", "httpcore", "telegram", "telegram.ext")


def telegram_chat_allowed(
    chat_id: int,
    *,
    allowed: Sequence[int],
    unrestricted: bool,
) -> bool:
    """Deny-by-default, identical to ``Settings.telegram_chat_allowed``."""
    if allowed:
        return chat_id in allowed
    return unrestricted


def _scrub(text: str, secrets: Sequence[str]) -> str:
    cleaned = text
    for secret in secrets:
        if secret and secret in cleaned:
            cleaned = cleaned.replace(secret, "<REDACTED>")
    return redact_secrets(cleaned)


class _SecretLogFilter(logging.Filter):
    """Redact the in-memory bot token and other secret shapes before emit."""

    def __init__(self, secrets: Sequence[str]) -> None:
        super().__init__()
        self._secrets = tuple(secrets)

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _scrub(record.msg, self._secrets)
        if record.args:
            record.args = tuple(
                _scrub(arg, self._secrets) if isinstance(arg, str) else arg
                for arg in record.args
            )
        return True


def install_log_redaction(token: str) -> None:
    """Install token redaction on the root logger and loguru, if present."""
    secrets = (token,) if token else ()
    filt = _SecretLogFilter(secrets)
    root = logging.getLogger()
    if not any(isinstance(item, _SecretLogFilter) for item in root.filters):
        root.addFilter(filt)
    for handler in root.handlers:
        if not any(isinstance(item, _SecretLogFilter) for item in handler.filters):
            handler.addFilter(filt)
    for name in _NOISY_HTTP_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        from loguru import logger as loguru_logger
    except ImportError:
        return

    def _patch(record: dict) -> None:
        message = record.get("message")
        if isinstance(message, str):
            record["message"] = _scrub(message, secrets)

    loguru_logger.configure(patcher=_patch)


def remember_token_for_traces(settings: HearthSettings, token: str) -> None:
    """Exact-redact ``token`` in traces.db. The value is not logged."""
    runtime = trace_db.get_tracing(settings)
    if runtime is not None and token:
        runtime.redactor.add_secret(token)


class HearthTelegramChannel(TelegramChannel):
    """Nanobot Telegram transport with Hearth allow rules and pairing left off."""

    def __init__(self, config: TelegramConfig, bus: MessageBus, settings: HearthSettings) -> None:
        super().__init__(config, bus)
        self._settings = settings
        self._allowed = tuple(settings.telegram_allowed_chat_ids)
        self._unrestricted = bool(settings.telegram_allow_unrestricted)
        self.send_progress = False
        self.send_tool_hints = False
        self.show_reasoning = False
        self.BOT_COMMANDS = [
            command for command in TelegramChannel.BOT_COMMANDS if command.command != "pairing"
        ]

    def __repr__(self) -> str:
        return "HearthTelegramChannel(token=<redacted>, streaming=False)"

    def is_allowed(self, sender_id: str) -> bool:
        # Chat id only. Do not consult nanobot's pairing store (that creates
        # ``pairing.json`` under the nanobot home).
        raw = str(sender_id).split("|", 1)[0]
        try:
            chat_id = int(raw)
        except ValueError:
            return False
        return telegram_chat_allowed(
            chat_id, allowed=self._allowed, unrestricted=self._unrestricted
        )

    async def _send_pairing_code_if_private(self, *args: object, **kwargs: object) -> None:
        return

    async def _on_start(self, update: object, context: object) -> None:
        del update, context

    async def _on_help(self, update: object, context: object) -> None:
        del update, context

    async def _on_callback_query(self, update: object, context: object) -> None:
        del update, context

    async def _process_forward_command(self, update: object) -> None:
        """Nanobot slash commands (including /pairing) never enter the bus."""
        del update

    async def _handle_message(
        self,
        sender_id: str,
        chat_id: str,
        content: str,
        media: list[str] | None = None,
        metadata: dict | None = None,
        session_key: str | None = None,
        is_dm: bool = False,
        authorization_id: str | None = None,
        require_existing_session: bool = False,
        session_generation: str | None = None,
    ) -> bool:
        del sender_id, is_dm, authorization_id
        try:
            numeric = int(str(chat_id))
        except ValueError:
            return False
        if not telegram_chat_allowed(
            numeric, allowed=self._allowed, unrestricted=self._unrestricted
        ):
            logger.info("dropping telegram chat_id=%s", numeric)
            return False
        # streaming stays off, so the bus message does not ask for early deltas.
        await self.bus.publish_inbound(
            InboundMessage(
                channel=self.name,
                sender_id=str(numeric),
                chat_id=str(numeric),
                content=content,
                media=list(media or []),
                metadata=dict(metadata or {}),
                session_key_override=session_key,
                session_generation=session_generation,
                require_existing_session=require_existing_session,
            )
        )
        return True

    async def _process_message_update(self, update: object) -> None:
        message = getattr(update, "message", None)
        user = getattr(update, "effective_user", None)
        if message is None or user is None:
            return
        text = str(getattr(message, "text", None) or "").strip()
        if not text or text.startswith("/"):
            return
        chat_id = getattr(message, "chat_id", None)
        if chat_id is None:
            chat = getattr(message, "chat", None)
            chat_id = getattr(chat, "id", None)
        if chat_id is None:
            return
        chat = getattr(message, "chat", None)
        is_private = getattr(chat, "type", "private") == "private"
        await self._handle_message(
            sender_id=str(chat_id),
            chat_id=str(chat_id),
            content=text,
            metadata={"message_id": getattr(message, "message_id", None)},
            is_dm=is_private,
        )


def build_telegram_channel(settings: HearthSettings, token: str) -> HearthTelegramChannel:
    """In-memory channel. Redirects nanobot's home before any channel import side effect."""
    if not token or not str(token).strip():
        raise RuntimeError("Telegram bot token is empty")
    bootstrap_hearth_nb(settings)
    blocked = [
        name
        for name in ("nanobot.webui", "nanobot.gateway", "nanobot.webui.remote_pairing")
        if name in sys.modules
    ]
    if blocked:
        raise RuntimeError(f"hearth-nb telegram must not import {', '.join(blocked)}")
    config = TelegramConfig(
        enabled=True,
        token=str(token).strip(),
        mode="polling",
        allow_from=[],
        streaming=False,
        inline_keyboards=False,
        rich_messages=False,
        reply_to_message=False,
        react_emoji="",
        use_proxy=False,
    )
    return HearthTelegramChannel(config, MessageBus(), settings)


async def accept_telegram_update(channel: HearthTelegramChannel, update: object) -> None:
    """Feed one Telegram update through the channel's message handler."""
    await channel._on_message(update, None)  # noqa: SLF001 — nanobot's PTB entry


async def deliver_turn(
    channel: HearthTelegramChannel,
    settings: HearthSettings,
    token: str,
    message: InboundMessage,
) -> None:
    """Run one bus message through chat() and send the finalized reply once."""
    remember_token_for_traces(settings, token)
    deliveries: list[str] = []
    try:
        reply = await chat(
            message.content,
            settings=settings,
            chat_id=str(message.chat_id),
            channel_deliveries=deliveries,
            trace_channel="telegram",
        )
    except Exception:
        logger.exception("telegram turn failed")
        reply = "Sorry, I could not complete that turn."
    if not reply:
        return
    # ``chat`` returns only after HearthIntegrityHook.finalize_content.
    await channel.send(
        OutboundMessage(channel="telegram", chat_id=str(message.chat_id), content=reply)
    )


async def dispatch_inbound_once(
    channel: HearthTelegramChannel,
    settings: HearthSettings,
    token: str,
) -> bool:
    """Deliver one queued inbound message. False when the bus is empty."""
    if channel.bus.inbound.empty():
        return False
    message = await channel.bus.consume_inbound()
    await deliver_turn(channel, settings, token, message)
    return True


async def serve_inbound(
    channel: HearthTelegramChannel,
    settings: HearthSettings,
    token: str,
) -> None:
    while True:
        message = await channel.bus.consume_inbound()
        try:
            await deliver_turn(channel, settings, token, message)
        except Exception:
            logger.exception("telegram delivery failed")


async def run_telegram_bot() -> None:
    token = require_test_bot_token()
    install_log_redaction(token)
    logging.basicConfig(level=os.environ.get("HEARTH_LOG_LEVEL", "INFO"))
    install_log_redaction(token)
    settings = load_settings()
    channel = build_telegram_channel(settings, token)
    if channel.supports_streaming or channel.config.streaming:
        raise RuntimeError("telegram streaming must stay off until after finalize")
    worker = asyncio.create_task(serve_inbound(channel, settings, token))
    loop = asyncio.get_running_loop()

    def _request_stop() -> None:
        asyncio.create_task(channel.stop())

    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _request_stop)
    try:
        await channel.start()
    finally:
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
        with contextlib.suppress(Exception):
            await channel.stop()


def main() -> None:
    asyncio.run(run_telegram_bot())
