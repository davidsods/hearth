"""Telegram Bot API long-polling loop for Hearth."""

from __future__ import annotations

import logging

from pydantic_ai import Agent
from telegram import Update
from telegram.ext import Application, ContextTypes, MessageHandler, filters

from hearth_daemon import PRODUCT_NAME
from hearth_daemon.agent import chat
from hearth_daemon.config import Settings

logger = logging.getLogger(__name__)


def _is_allowed(chat_id: int, settings: Settings) -> bool:
    allowed = settings.telegram_allowed_chat_ids
    if not allowed:
        return True
    return chat_id in allowed


async def _on_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    settings: Settings = context.application.bot_data["settings"]
    agent: Agent[None, str] = context.application.bot_data["agent"]

    message = update.effective_message
    user = update.effective_user
    chat_obj = update.effective_chat
    if message is None or chat_obj is None or not message.text:
        return

    chat_id = chat_obj.id
    if not _is_allowed(chat_id, settings):
        logger.warning("Ignoring message from unauthorized chat_id=%s", chat_id)
        await message.reply_text(
            f"{PRODUCT_NAME} is not enabled for this chat. Ask the owner to allow your chat ID."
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
        reply = await chat(agent, text)
    except Exception:
        logger.exception("Agent failed for chat_id=%s", chat_id)
        await message.reply_text(
            f"{PRODUCT_NAME} hit an error talking to the local model. "
            "Check that Ollama is running and the configured model is pulled."
        )
        return

    await message.reply_text(reply or "(empty reply)")


def build_telegram_app(settings: Settings, agent: Agent[None, str]) -> Application:
    """Build a python-telegram-bot Application wired to the Hearth agent."""
    token = settings.require_telegram_token()
    application = Application.builder().token(token).build()
    application.bot_data["settings"] = settings
    application.bot_data["agent"] = agent
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _on_text))
    return application
