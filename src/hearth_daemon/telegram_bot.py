"""Telegram Bot API long-polling loop for Hearth."""

from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import Application, ContextTypes, MessageHandler, filters

from hearth_daemon import PRODUCT_NAME
from hearth_daemon.config import Settings
from hearth_daemon.session import ConversationService

logger = logging.getLogger(__name__)


async def _on_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    settings: Settings = context.application.bot_data["settings"]
    conversation: ConversationService = context.application.bot_data["conversation"]

    message = update.effective_message
    user = update.effective_user
    chat_obj = update.effective_chat
    if message is None or chat_obj is None or not message.text:
        return

    chat_id = chat_obj.id
    if not settings.telegram_chat_allowed(chat_id):
        logger.warning("Ignoring message from unauthorized chat_id=%s", chat_id)
        await message.reply_text(
            f"{PRODUCT_NAME} is not enabled for this chat. "
            "Ask the owner to add your chat ID to HEARTH_TELEGRAM_ALLOWED_CHAT_IDS "
            "(deny-by-default), or for local dogfooding only set "
            "HEARTH_TELEGRAM_ALLOW_UNRESTRICTED=true."
        )
        return

    text = message.text.strip()
    if not text:
        return

    logger.info(
        "Inbound Telegram message chat_id=%s user=%s chars=%d",
        chat_id,
        getattr(user, "id", None),
        len(text),
    )

    try:
        result = await conversation.handle_turn(str(chat_id), text)
    except Exception:
        logger.exception("Agent failed for chat_id=%s", chat_id)
        await message.reply_text(
            f"{PRODUCT_NAME} hit an error talking to the local model. "
            "Check that Ollama is running and the configured model is pulled."
        )
        return

    await message.reply_text(result.reply or "(empty reply)")


def build_telegram_app(settings: Settings, conversation: ConversationService) -> Application:
    """Build a python-telegram-bot Application wired to the Hearth conversation service."""
    token = settings.require_telegram_token()
    application = Application.builder().token(token).build()
    application.bot_data["settings"] = settings
    application.bot_data["conversation"] = conversation
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _on_text))
    return application
