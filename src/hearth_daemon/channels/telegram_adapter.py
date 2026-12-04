"""Telegram Bot API adapter (long polling)."""

from __future__ import annotations

import asyncio
import logging
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path

from telegram import Update
from telegram.error import NetworkError, RetryAfter, TimedOut
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from hearth_daemon import PRODUCT_NAME
from hearth_daemon.channels.base import ChannelAdapter, InboundMessage
from hearth_daemon.config import Settings
from hearth_daemon.documents.extract import classify_document, fallback_filename, safe_display_name
from hearth_daemon.documents.files import make_download_dir, safe_file_key
from hearth_daemon.documents.types import InboundDocument
from hearth_daemon.session import ConversationService
from hearth_daemon.tracing import trace_event

logger = logging.getLogger(__name__)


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


async def _on_document(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Download a Telegram document locally, then extract. Never logs the file body."""
    adapter: TelegramAdapter = context.application.bot_data["adapter"]
    message = update.effective_message
    chat_obj = update.effective_chat
    user = update.effective_user
    if message is None or chat_obj is None or message.document is None:
        return
    document = message.document
    caption = (message.caption or "").strip()
    filename = fallback_filename(document.file_name, document.mime_type)
    file_key = safe_file_key(getattr(document, "file_unique_id", None) or document.file_id)
    sender = str(chat_obj.id)
    probe = InboundMessage(
        channel="telegram",
        sender_id=sender,
        text=caption or "document",
        display_name=getattr(user, "full_name", None),
    )
    if not adapter._sender_allowed(probe):
        await adapter._on_unauthorized_sender(probe)
        return

    file_size = document.file_size
    max_bytes = adapter.settings.document_max_bytes
    preset: str | None = None
    if file_size is not None and file_size > max_bytes:
        preset = "oversize"
    elif classify_document(filename, document.mime_type) is None:
        preset = "unsupported"

    tmp_dir: Path | None = None
    path: Path | None = None
    if preset is None:
        try:
            tmp_dir = make_download_dir(adapter.settings.data_dir)
            path = tmp_dir / safe_display_name(filename)
            tg_file = await context.bot.get_file(document.file_id)
            await tg_file.download_to_drive(custom_path=str(path))
            size = path.stat().st_size if path.is_file() else -1
            logger.info("Telegram document downloaded bytes=%s", size)
        except Exception as exc:
            logger.warning(
                "Telegram document download failed reason=download_error error_type=%s",
                type(exc).__name__,
            )
            preset = "download_error"
            path = None
    else:
        logger.info(
            "Telegram document rejected reason=%s bytes=%s",
            preset,
            file_size if file_size is not None else -1,
        )

    inbound = InboundMessage(
        channel="telegram",
        sender_id=sender,
        text=caption,
        display_name=getattr(user, "full_name", None),
        document=InboundDocument(
            filename=filename,
            file_key=file_key,
            path=path,
            mime_type=document.mime_type,
            declared_bytes=file_size,
            preset_reason=preset,
        ),
    )
    try:
        await adapter.handle_inbound(inbound)
    finally:
        if tmp_dir is not None and tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)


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


async def _on_badreply(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """``/badreply`` captures the last turn as a draft eval case (HEA-95).

    Owner chat only. The reply is the saved path. No model call.
    """
    adapter: TelegramAdapter = context.application.bot_data["adapter"]
    message = update.effective_message
    chat_obj = update.effective_chat
    if message is None or chat_obj is None:
        return
    from hearth_daemon.eval.capture import telegram_badreply_reply

    try:
        arg_text = " ".join(context.args or [])
        reply = telegram_badreply_reply(adapter.settings, int(chat_obj.id), arg_text)
    except Exception:
        logger.warning("/badreply failed", exc_info=True)
        reply = "Could not save an eval draft from that turn."
        if not adapter.settings.telegram_allowed_chat_ids or int(chat_obj.id) != int(
            adapter.settings.telegram_allowed_chat_ids[0]
        ):
            return
    if reply is None:
        logger.info("Ignoring /badreply from a non-owner chat")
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
        self._application.add_handler(CommandHandler("traces", _on_traces))
        self._application.add_handler(CommandHandler("badreply", _on_badreply))
        self._application.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, _on_text)
        )
        self._application.add_handler(MessageHandler(filters.Document.ALL, _on_document))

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