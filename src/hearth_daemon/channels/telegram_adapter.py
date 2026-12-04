"""Telegram Bot API adapter (long polling)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from telegram import Update
from telegram.error import NetworkError, RetryAfter, TimedOut
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from hearth_daemon import PRODUCT_NAME
from hearth_daemon.channels.base import ChannelAdapter, InboundMessage
from hearth_daemon.config import Settings
from hearth_daemon.session import ConversationService
from hearth_daemon.telegram_pairing import try_pair_private_start
from hearth_daemon.tracing import trace_event

logger = logging.getLogger(__name__)


async def _on_start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    adapter: TelegramAdapter = context.application.bot_data["adapter"]
    message = update.effective_message
    chat_obj = update.effective_chat
    if message is None or chat_obj is None or not message.text:
        return

    paired, reply = try_pair_private_start(
        chat_id=int(chat_obj.id),
        chat_type=getattr(chat_obj, "type", None),
        message_text=message.text,
        settings=adapter.settings,
    )
    if paired and reply:
        await adapter.send_text(str(chat_obj.id), reply)
        return

    inbound = InboundMessage(
        channel="telegram",
        sender_id=str(chat_obj.id),
        text=message.text,
        display_name=getattr(update.effective_user, "full_name", None),
    )
    await adapter.handle_inbound(inbound)


async def _on_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    adapter: TelegramAdapter = context.application.bot_data["adapter"]
    message = update.effective_message
    user = update.effective_user
    chat_obj = update.effective_chat
    if message is None or chat_obj is None or not message.text:
        return

    inbound = InboundMessage(
        channel="telegram",
        sender_id=str(chat_obj.id),
        text=message.text,
        display_name=getattr(user, "full_name", None),
    )
    await adapter.handle_inbound(inbound)


async def _on_traces(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """``/traces [N|id]`` — owner chat only; other chats get no reply (HEA-77)."""
    adapter: TelegramAdapter = context.application.bot_data["adapter"]
    message = update.effective_message
    chat_obj = update.effective_chat
    if message is None or chat_obj is None:
        return
    from hearth_daemon.traces_cli import telegram_traces_reply

    try:
        arg_text = " ".join(context.args or [])
        reply = telegram_traces_reply(adapter.settings, int(chat_obj.id), arg_text)
    except Exception:
        logger.warning("/traces failed", exc_info=True)
        reply = "Could not read traces (see daemon log)."
        if not adapter.settings.telegram_allowed_chat_ids or int(chat_obj.id) != int(
            adapter.settings.telegram_allowed_chat_ids[0]
        ):
            return
    if reply is None:
        logger.info("Ignoring /traces from a non-owner chat")
        return
    await adapter.send_text(str(chat_obj.id), reply)


class TelegramAdapter(ChannelAdapter):
    name = "telegram"

    def __init__(self, settings: Settings, conversation: ConversationService) -> None:
        super().__init__(settings, conversation)
        token = settings.require_telegram_token()
        builder = Application.builder().token(token)
        if settings.telegram_bot_api_base_url:
            base = settings.telegram_bot_api_base_url.rstrip("/")
            builder = builder.base_url(f"{base}/bot").base_file_url(f"{base}/file/bot")
        self._application = builder.build()
        self._application.bot_data["adapter"] = self
        self._application.add_handler(CommandHandler("start", _on_start))
        self._application.add_handler(CommandHandler("traces", _on_traces))
        self._application.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, _on_text)
        )

    def _sender_allowed(self, message: InboundMessage) -> bool:
        try:
            chat_id = int(message.sender_id)
        except ValueError:
            return False
        return self.settings.telegram_chat_allowed(chat_id)

    def _deny_message(self, channel: str) -> str:
        return (
            f"{PRODUCT_NAME} is not enabled for this chat. "
            "Ask the owner to add your chat ID to HEARTH_TELEGRAM_ALLOWED_CHAT_IDS "
            "(deny-by-default), or for local dogfooding only set "
            "HEARTH_TELEGRAM_ALLOW_UNRESTRICTED=true."
        )

    async def _on_unauthorized_sender(self, message: InboundMessage) -> None:
        """Telegram deny-by-default: drop silently (no outbound message to strangers)."""

    async def start(self) -> None:
        await self._application.initialize()
        await self._application.start()
        assert self._application.updater is not None
        await self._application.updater.start_polling(drop_pending_updates=True)
        logger.info(
            "%s Telegram long-poll active (no inbound ports opened by the daemon).",
            PRODUCT_NAME,
        )

    async def stop(self) -> None:
        if self._application.updater is not None:
            await self._application.updater.stop()
        await self._application.stop()
        await self._application.shutdown()

    async def send_text(self, sender_id: str, text: str) -> None:
        await send_with_retry(
            lambda: self._application.bot.send_message(chat_id=int(sender_id), text=text)
        )


_SEND_BACKOFF_SEC = (0.5, 1.5, 4.0)


async def send_with_retry(send: Callable[[], Awaitable[object]]) -> None:
    """Deliver one outbound message, retrying transient connect failures.

    A TLS/connect blip to api.telegram.org dropped a finished reply (PIP-54 round trip
    3). Only errors raised before the request reached Telegram are retried (connect
    errors, RetryAfter), so a reply is never sent twice; TimedOut is not retried
    because the message may already have been delivered.
    """
    attempts = len(_SEND_BACKOFF_SEC) + 1
    for attempt in range(attempts):
        try:
            await send()
            return
        except RetryAfter as exc:
            if attempt == attempts - 1:
                raise
            raw = getattr(exc, "retry_after", 1) or 1
            delay = raw.total_seconds() if hasattr(raw, "total_seconds") else float(raw)
            logger.warning("Telegram send rate-limited; retrying in %.1fs", delay)
            trace_event("telegram.send_retry", attempt=attempt + 1, reason="RetryAfter", delay_s=delay)
            await asyncio.sleep(min(delay, 30.0))
        except TimedOut:
            raise
        except NetworkError as exc:
            if attempt == attempts - 1:
                raise
            delay = _SEND_BACKOFF_SEC[attempt]
            trace_event(
                "telegram.send_retry", attempt=attempt + 1, reason=type(exc).__name__, delay_s=delay
            )
            logger.warning(
                "Telegram send failed (%s); retry %d/%d in %.1fs",
                type(exc).__name__,
                attempt + 1,
                attempts - 1,
                delay,
            )
            await asyncio.sleep(delay)


def build_telegram_adapter(
    settings: Settings, conversation: ConversationService
) -> TelegramAdapter:
    return TelegramAdapter(settings, conversation)