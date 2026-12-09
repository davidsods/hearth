"""Send one local file to the owner's Telegram chat (HEA-113)."""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)


async def send_telegram_file(chat_id: str, path: Path) -> bool:
    """True only when Telegram accepted the upload. Never logs the token or contents."""
    try:
        from telegram import Bot

        from hearth_nb.channels.telegram import _resolve_telegram_token

        async with Bot(_resolve_telegram_token()) as bot:
            with path.open("rb") as handle:
                await bot.send_document(chat_id=int(chat_id), document=handle, filename=path.name)
    except Exception as exc:
        # The exception text can carry the bot URL, so only its type is logged.
        logger.warning("telegram file send failed error_type=%s", type(exc).__name__)
        return False
    return True
