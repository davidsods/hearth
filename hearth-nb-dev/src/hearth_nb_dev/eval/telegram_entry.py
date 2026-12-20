"""Hermetic eval turns through the nb Telegram inbound path (HEA-213)."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, AsyncIterator, Iterator

_EVAL_TG_CHAT_ID = 111_111_111
_EVAL_TG_TOKEN = "123456789:AAFakeTelegramTokenValue_abcdefghijk"


@contextmanager
def _eval_telegram_home(work_dir: Any) -> Iterator[None]:
    """Install a fake test-bot token under a throwaway HOME."""
    from hearth_nb import test_bot_token as token_mod

    home = work_dir / "eval-tg-home"
    env_path = home / ".hearth" / "test-bot.env"
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(f"HEARTH_TELEGRAM_BOT_TOKEN={_EVAL_TG_TOKEN}\n", encoding="utf-8")
    prev_home = os.environ.get("HOME")
    prev_bot = os.environ.get(token_mod.BOT_ENV_VAR)
    prev_allowed = os.environ.get(token_mod.ALLOWED_IDS_ENV_VAR)
    os.environ["HOME"] = str(home)
    os.environ.pop(token_mod.BOT_ENV_VAR, None)
    os.environ.setdefault(token_mod.ALLOWED_IDS_ENV_VAR, "111:hearth_test_davidsods_bot")
    fetch_prev = getattr(token_mod, "_fetch_get_me", None)

    def _fake_get_me(_token: str) -> dict[str, object]:
        return {"ok": True, "result": {"id": 111, "username": "hearth_test_davidsods_bot"}}

    token_mod._fetch_get_me = _fake_get_me  # type: ignore[attr-defined]
    try:
        yield
    finally:
        if fetch_prev is not None:
            token_mod._fetch_get_me = fetch_prev  # type: ignore[attr-defined]
        if prev_allowed is None:
            os.environ.pop(token_mod.ALLOWED_IDS_ENV_VAR, None)
        else:
            os.environ[token_mod.ALLOWED_IDS_ENV_VAR] = prev_allowed
        if prev_bot is None:
            os.environ.pop(token_mod.BOT_ENV_VAR, None)
        else:
            os.environ[token_mod.BOT_ENV_VAR] = prev_bot
        if prev_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = prev_home


@asynccontextmanager
async def _capturing_channel(settings: Any) -> AsyncIterator[tuple[Any, Any, list[str]]]:
    from hearth_nb.channels.telegram import build_telegram_channel

    sent: list[str] = []
    tg_settings = replace(
        settings,
        telegram_allowed_chat_ids=(_EVAL_TG_CHAT_ID,),
        telegram_allow_unrestricted=False,
    )
    channel = build_telegram_channel(tg_settings, _EVAL_TG_TOKEN)

    async def _send(message: object) -> None:
        sent.append(str(getattr(message, "content", "")))

    channel.send = _send  # type: ignore[method-assign]
    yield channel, tg_settings, sent



class _OfflineBotApiRequest:
    """HEA-275: in-process stand-in for the Bot API; records outbound texts."""

    def __init__(self, sent: list[str]) -> None:
        from telegram.request import BaseRequest

        sent_texts = sent

        class _Request(BaseRequest):  # type: ignore[misc]
            @property
            def read_timeout(self) -> float | None:
                return None

            async def initialize(self) -> None:
                return None

            async def shutdown(self) -> None:
                return None

            async def do_request(
                self, url: str, method: str, request_data: Any = None, **_kwargs: Any
            ) -> tuple[int, bytes]:
                import json

                endpoint = url.rsplit("/", 1)[-1].lower()
                params = request_data.parameters if request_data is not None else {}
                if endpoint == "getme":
                    result: Any = {
                        "id": 1,
                        "is_bot": True,
                        "first_name": "eval",
                        "username": "hearth_test_davidsods_bot",
                    }
                elif endpoint == "sendmessage":
                    sent_texts.append(str(params.get("text") or ""))
                    result = {
                        "message_id": 1,
                        "date": 0,
                        "chat": {"id": _EVAL_TG_CHAT_ID, "type": "private"},
                        "text": str(params.get("text") or ""),
                    }
                else:
                    result = True
                return 200, json.dumps({"ok": True, "result": result}).encode("utf-8")

        self.request = _Request()


class _OfflinePollingUpdater:
    """Updater stand-in: records polling state without sockets or HTTP clients."""

    def __init__(self) -> None:
        self.running = False

    async def initialize(self) -> None:
        return None

    async def stop(self) -> None:
        self.running = False

    async def start_polling(self, *_args: Any, **_kwargs: Any) -> None:
        self.running = True

    async def shutdown(self) -> None:
        self.running = False


def _register_nanobot_handlers(channel: Any) -> None:
    """Mirror nanobot TelegramChannel._start_app handler registration (same order/groups)."""
    from telegram.ext import CallbackQueryHandler, MessageHandler, filters

    app = channel._app
    app.add_handler(MessageHandler(filters.Regex(r"^/start(?:@\w+)?$"), channel._on_start))
    app.add_handler(
        MessageHandler(
            filters.Regex(type(channel).TELEGRAM_BUS_SLASH_COMMAND_RE), channel._forward_command
        )
    )
    app.add_handler(
        MessageHandler(
            filters.Regex(type(channel).TELEGRAM_DEDICATED_COMMAND_RE), channel._forward_command
        )
    )
    app.add_handler(MessageHandler(filters.Regex(r"^/help(?:@\w+)?$"), channel._on_help))
    app.add_handler(
        MessageHandler(
            (
                filters.TEXT
                | filters.PHOTO
                | filters.VIDEO
                | filters.VIDEO_NOTE
                | filters.ANIMATION
                | filters.VOICE
                | filters.AUDIO
                | filters.Document.ALL
                | filters.LOCATION
            )
            & ~filters.COMMAND,
            channel._on_message,
        )
    )
    if channel.config.inline_keyboards:
        app.add_handler(CallbackQueryHandler(channel._on_callback_query))


# Loop-safe locks: one asyncio.Lock per running event loop (HEA-275 review).
_EVAL_HOME_LOCKS: Any = None
_OFFLINE_START_LOCKS: Any = None


def _loop_lock(kind: str) -> Any:
    import asyncio
    import weakref

    global _EVAL_HOME_LOCKS, _OFFLINE_START_LOCKS
    if _EVAL_HOME_LOCKS is None:
        _EVAL_HOME_LOCKS = weakref.WeakKeyDictionary()
        _OFFLINE_START_LOCKS = weakref.WeakKeyDictionary()
    locks = _EVAL_HOME_LOCKS if kind == "home" else _OFFLINE_START_LOCKS
    loop = asyncio.get_running_loop()
    lock = locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        locks[loop] = lock
    return lock


def _eval_home_lock() -> Any:
    return _loop_lock("home")


def _offline_start_lock() -> Any:
    return _loop_lock("start")


async def _start_offline_application(channel: Any, sent: list[str]) -> Any:
    """Run the production Hearth startup (which registers /why) on an offline app.

    Nanobot startup is reached through super(), so the parent class method is
    wrapped briefly; the wrapper sends only this eval channel through the offline
    startup and delegates every other channel to the real nanobot startup.
    The replacement builds the PTB Application with offline Bot API transports and
    registers nanobot's own handlers in nanobot's order.
    """
    from nanobot.channels.telegram.runtime import TelegramChannel
    from telegram.ext import ApplicationBuilder

    offline = _OfflineBotApiRequest(sent).request

    async def _offline_parent_start(this: Any) -> None:
        app = (
            ApplicationBuilder()
            .token(_EVAL_TG_TOKEN)
            .request(offline)
            .get_updates_request(offline)
            .build()
        )
        app.updater = _OfflinePollingUpdater()  # type: ignore[assignment]
        this._app = app
        this._app.add_error_handler(this._on_error)
        _register_nanobot_handlers(this)
        await app.initialize()
        await app.start()
        bot_info = await app.bot.get_me()
        this._bot_user_id = getattr(bot_info, "id", None)
        this._bot_username = getattr(bot_info, "username", None)
        try:
            await app.bot.set_my_commands(this.BOT_COMMANDS)
        except Exception:  # noqa: BLE001 - mirrors nanobot: command menu failures are non-fatal
            pass
        await app.updater.start_polling()
        this._app_ready.set()

    # HearthTelegramChannel._start_app reaches nanobot startup through super(),
    # which resolves on the parent class, so swap it there under a lock and
    # always restore it.
    async with _offline_start_lock():
        prev_start = TelegramChannel.__dict__["_start_app"]

        async def _selective_parent_start(this: Any) -> None:
            if this is channel:
                await _offline_parent_start(this)
            else:
                await prev_start(this)

        TelegramChannel._start_app = _selective_parent_start  # type: ignore[method-assign]
        try:
            # Production HearthTelegramChannel._start_app: edit guard, then the
            # badreply/traces/why CommandHandlers (why only when why_enabled()).
            await type(channel)._start_app(channel)
        finally:
            TelegramChannel._start_app = prev_start  # type: ignore[method-assign]
    return channel._app


async def _dispatch_registered_command(channel: Any, prompt: str, sent: list[str]) -> str:
    """Deliver a command update through the channel's registered PTB handlers."""
    from telegram import Update

    try:
        app = await _start_offline_application(channel, sent)
    except BaseException:
        # Startup failed partway (e.g. registration raised): still shut the app down.
        partial = getattr(channel, "_app", None)
        if partial is not None:
            await _shutdown_app(partial)
        raise
    if app is None:
        return ""
    command = prompt.split(maxsplit=1)[0]
    message = {
        "message_id": 1,
        "date": 1700000000,
        "chat": {"id": _EVAL_TG_CHAT_ID, "type": "private"},
        "from": {"id": _EVAL_TG_CHAT_ID, "is_bot": False, "first_name": "Eval"},
        "text": prompt,
        "entities": [{"type": "bot_command", "offset": 0, "length": len(command)}],
    }
    before = len(sent)
    try:
        await app.process_update(Update.de_json({"update_id": 1, "message": message}, app.bot))
    finally:
        await _shutdown_app(app)
    return sent[-1] if len(sent) > before else ""


async def _shutdown_app(app: Any) -> None:
    if app.running:
        await app.stop()
    await app.shutdown()

async def run_eval_telegram_turn(
    settings: Any,
    work_dir: Any,
    *,
    prompt: str,
    inbound_document: Any | None,
    prior_messages: list[tuple[str, str]] | None,
) -> str:
    """Deliver one eval turn via Telegram inbound handlers."""
    from hearth_nb.channels.telegram import accept_telegram_update, deliver_turn
    from hearth_nb.documents.types import InboundDocument
    from hearth_nb.why_command import why_enabled

    # HEA-275: the HOME / token-lookup swap is process-global, so overlapping
    # eval Telegram turns must not interleave their save/restore.
    async with _eval_home_lock():
        with _eval_telegram_home(work_dir):
            async with _capturing_channel(settings) as (channel, tg_settings, sent):
                chat_id = _EVAL_TG_CHAT_ID
                if inbound_document is not None:
                    if not isinstance(inbound_document, InboundDocument):
                        raise TypeError("inbound_document must be InboundDocument")
                    await channel._deliver_document_turn(  # noqa: SLF001
                        str(chat_id), prompt, inbound_document
                    )
                else:

                    class _Chat:
                        id = chat_id
                        type = "private"

                    class _User:
                        id = chat_id
                        username = None
                        first_name = "Eval"
                        is_bot = False  # HEA-333: synthetic eval sender is the private chat owner, a human.

                    class _Message:
                        message_id = 1
                        # Module constant, not the local: a class body can't read
                        # an enclosing function's local it also assigns (HEA-221).
                        chat_id = _EVAL_TG_CHAT_ID
                        chat = _Chat()
                        text = prompt

                        async def reply_text(self, text: str) -> None:
                            sent.append(text)

                    message = _Message()
                    update = SimpleNamespace(
                        message=message,
                        effective_message=message,
                        effective_chat=message.chat,
                        effective_user=_User(),
                    )
                    if prompt.split(maxsplit=1)[:1] == ["/why"] and why_enabled():
                        # HEA-275: dispatch through the production PTB command
                        # registration (HearthTelegramChannel._start_app adds
                        # CommandHandler("why", ...)), so a removed or miswired
                        # registration fails the /why cases instead of passing.
                        return await _dispatch_registered_command(channel, prompt, sent)
                    await accept_telegram_update(channel, update)
                    if channel.bus.inbound.empty():
                        return ""
                    message = await channel.bus.consume_inbound()
                    await deliver_turn(
                        channel,
                        tg_settings,
                        _EVAL_TG_TOKEN,
                        message,
                        prior_messages=prior_messages,
                    )
                return sent[-1] if sent else ""
