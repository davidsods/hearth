"""Telegram Bot API adapter (long polling)."""

from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from hearth_daemon import PRODUCT_NAME
from hearth_daemon.channels.base import ChannelAdapter, InboundMessage
from hearth_daemon.config import Settings
from hearth_daemon.session import ConversationService
from hearth_daemon.telegram_pairing import try_pair_private_start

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


class TelegramAdapter(ChannelAdapter):
    name = "telegram"

    def __init__(self, settings: Settings, conversation: ConversationService) -> None:
        super().__init__(settings, conversation)
        token = settings.require_telegram_token()
        self._application = Application.builder().token(token).build()
        self._application.bot_data["adapter"] = self
        self._application.add_handler(CommandHandler("start", _on_start))
        self._application.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, _on_text)
        )

    def _sender_allowed(self, message: InboundMessage) -> bool:
        try:
            chat_id = int(message.sender_id)
        except ValueError:
            return False
        return self.settings.telegram_chat_allowed(chat_id)

    async def handle_inbound(self, message: InboundMessage) -> None:
        """Deny-by-default: unauthorized Telegram chats get no assistant reply."""
        from hearth_daemon.channels.hub import thread_id_for

        if not self._sender_allowed(message):
            logger.warning(
                "Ignoring unauthorized %s sender_id=%s",
                message.channel,
                message.sender_id,
            )
            return

        thread_id = thread_id_for(message.channel, message.sender_id)
        text = message.text.strip()
        if not text:
            return

        logger.info(
            "Inbound %s sender=%s chars=%d",
            message.channel,
            message.sender_id,
            len(text),
        )

        try:
            result = await self.conversation.handle_turn(thread_id, text)
        except Exception:
            logger.exception(
                "Agent failed for %s sender_id=%s", message.channel, message.sender_id
            )
            await self.send_text(
                message.sender_id,
                (
                    "Hearth hit an error talking to the local model. "
                    "Check that Ollama is running and the configured model is pulled."
                ),
            )
            return

        await self.send_text(message.sender_id, result.reply or "(empty reply)")

    def _deny_message(self, channel: str) -> str:
        return (
            f"{PRODUCT_NAME} is not enabled for this chat. "
            "Ask the owner to add your chat ID to HEARTH_TELEGRAM_ALLOWED_CHAT_IDS "
            "(deny-by-default), or for local dogfooding only set "
            "HEARTH_TELEGRAM_ALLOW_UNRESTRICTED=true."
        )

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
        await self._application.bot.send_message(chat_id=int(sender_id), text=text)


def build_telegram_adapter(
    settings: Settings, conversation: ConversationService
) -> TelegramAdapter:
    return TelegramAdapter(settings, conversation)