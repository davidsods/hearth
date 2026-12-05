"""Minimal Telegram long-polling bot for the nb-test daemon (plain chat only)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal

from telegram import Update
from telegram.ext import Application, ContextTypes, MessageHandler, filters

from hearth_nb.app import chat, load_settings
from hearth_nb.test_bot_token import require_test_bot_token

logger = logging.getLogger(__name__)

_ROUNDTRIP_SYSTEM = (
    "You are Hearth, a helpful personal assistant running on the user's Mac. "
    "Answer briefly in plain text."
)


async def _on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None or not message.text:
        return
    text = message.text.strip()
    if not text:
        return
    settings = context.application.bot_data.get("settings")
    try:
        reply = await chat(text, settings=settings, system_prompt=_ROUNDTRIP_SYSTEM)
    except Exception:
        logger.exception("nb-test chat turn failed")
        await message.reply_text("Sorry, I could not complete that turn.")
        return
    if reply:
        await message.reply_text(reply[:4000])


def build_application(*, token: str, settings: object) -> Application:
    app = Application.builder().token(token).build()
    app.bot_data["settings"] = settings
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _on_text))
    return app


async def run_telegram_bot() -> None:
    logging.basicConfig(level=os.environ.get("HEARTH_LOG_LEVEL", "INFO"))
    token = require_test_bot_token()
    settings = load_settings()
    app = build_application(token=token, settings=settings)
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()

    def _request_stop() -> None:
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _request_stop)

    await app.initialize()
    await app.start()
    updater = app.updater
    try:
        if updater is not None:
            await updater.start_polling(drop_pending_updates=True)
        await stop.wait()
    finally:
        if updater is not None and updater.running:
            await updater.stop()
        await app.stop()
        await app.shutdown()


def main() -> None:
    asyncio.run(run_telegram_bot())