"""Local HEA-511 pairing boundary for the existing Telegram adapter."""

from __future__ import annotations

import json
import os
import secrets
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from uuid import UUID

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, User
from telegram.error import TelegramError
from telegram.ext import Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, TypeHandler, filters

CALLBACK_PREFIX = "hearth-link:"
WINDOW_SECONDS = 300


def _read(path: Path) -> dict:
    with suppress(OSError, ValueError):
        if isinstance(value := json.loads(path.read_text(encoding="utf-8")), dict):
            return value
    return {}


def _write(path: Path, value: dict) -> None:
    with tempfile.TemporaryDirectory(dir=path.parent) as scratch:
        with tempfile.NamedTemporaryFile(dir=scratch, delete=False) as pending:
            pending.write(json.dumps(value).encode())
        os.replace(pending.name, path)


def _positive_id(value: object) -> bool:
    return type(value) is int and 0 < value < 2**63


def private_user(update: Update) -> User | None:
    chat, user = update.effective_chat, update.effective_user
    if (chat is not None and user is not None and chat.type == "private" and not user.is_bot
            and _positive_id(chat.id) and chat.id == user.id):
        return user
    return None


class TelegramPairing:
    def __init__(self, data_dir: Path, bot_id: int = 0) -> None:
        self._bot_id = bot_id
        self._selection = data_dir / "telegram-link.json"
        self._receipt = data_dir / "telegram-link-receipt.json"
        self._bot = data_dir / "telegram-link-bot.json"
        self._challenge: tuple[str, int, str] | None = None

    def clear_bot(self) -> None:
        self._bot_id = 0
        self._challenge = None
        self._bot.unlink(missing_ok=True)

    def install(self, app: Application) -> None:
        def consume(handler):
            async def handle(update: Update, _context) -> None:
                await handler(update)
                raise ApplicationHandlerStop
            return handle

        async def guard(update: Update, _context) -> None:
            if (user := private_user(update)) is None or user.id not in self.allowed_chat_ids():
                raise ApplicationHandlerStop

        app.add_handlers([
            CommandHandler("pair", consume(self.on_pair_command), filters=filters.UpdateType.MESSAGE),
            CallbackQueryHandler(consume(self.on_pair_callback), pattern="^" + CALLBACK_PREFIX),
            TypeHandler(Update, guard),
        ], group=-2)
        _write(self._bot, {"botId": app.bot.id, "username": app.bot.username})
        self._bot_id = app.bot.id

    def _current(self, phase: str) -> dict:
        selection = _read(self._selection)
        bot_id = selection.get("botId")
        matches = selection.get("state") == phase and _positive_id(bot_id) and bot_id == self._bot_id
        return selection if matches else {}

    def _pending(self, user: User) -> str | None:
        selection = self._current("pending")
        target = selection.get("target")
        expiry = selection.get("expires")
        request_id = selection.get("requestId")
        if (
            not (target == str(user.id) or (user.username and target == "@" + user.username.lower()))
            or type(expiry) not in (int, float)
            or not 0 < expiry - time.time() <= WINDOW_SECONDS
            or not isinstance(request_id, str)
        ):
            return None
        with suppress(ValueError):
            return request_id if str(UUID(request_id)) == request_id else None
        return None

    def allowed_chat_ids(self) -> tuple[int, ...]:
        """Read the approved allowlist afresh. Empty means deny everyone."""
        selection = self._current("approved")
        chat_id = selection.get("chatId")
        request_id = selection.get("requestId")
        if not _positive_id(chat_id) or not isinstance(request_id, str):
            return ()
        receipt = _read(self._receipt)
        if (receipt.get("requestId") == request_id
                and _positive_id(receipt.get("botId")) and receipt["botId"] == self._bot_id
                and _positive_id(receipt.get("chatId")) and receipt["chatId"] == chat_id):
            return (chat_id,)
        return ()

    async def on_pair_command(self, update: Update) -> None:
        if (message := update.message) is None or (user := private_user(update)) is None:
            return
        if not (request_id := self._pending(user)) or _read(self._receipt).get("requestId") == request_id:
            return
        code = CALLBACK_PREFIX + secrets.token_urlsafe(24)
        self._challenge = (request_id, user.id, code)
        with suppress(TelegramError):
            await message.reply_text(
                "Confirm this chat, then finish linking in Hearth on your Mac.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Confirm chat", callback_data=code)]]),
            )

    def _redeem(self, user: User, value: str) -> bool:
        if self._challenge is None or not (request_id := self._pending(user)):
            return False
        expected_request, expected_chat, expected_value = self._challenge
        identity_matches = (request_id, user.id) == (expected_request, expected_chat)
        if not (identity_matches and value.isascii() and secrets.compare_digest(value, expected_value)):
            return False
        with suppress(OSError):
            _write(self._receipt, {"requestId": request_id, "botId": self._bot_id, "chatId": user.id})
            self._challenge = None
            return True
        return False

    async def on_pair_callback(self, update: Update) -> None:
        query = update.callback_query
        if query is None or not isinstance(query.data, str) or not query.data.startswith(CALLBACK_PREFIX):
            return
        user = private_user(update)
        accepted = user is not None and self._redeem(user, query.data)
        with suppress(TelegramError):
            await query.answer(
                "Chat confirmed. Finish linking on your Mac." if accepted else "This link is invalid or expired."
            )


def pairing_allows(channel, chat_id: str | int) -> bool:
    pairing = getattr(channel, "_pairing", None)
    return pairing is None or str(chat_id) in map(str, pairing.allowed_chat_ids())
