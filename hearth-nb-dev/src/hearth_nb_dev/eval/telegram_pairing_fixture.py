"""Drive HEA-511 with synthetic updates and a mocked Bot API and assistant."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from nanobot.bus.events import OutboundMessage
from telegram import Update
from telegram.ext import Updater
from telegram.request import HTTPXRequest

from hearth_nb.app import HearthSettings
from hearth_nb.channels import telegram

BOT_ID = 991_111
TOKEN = "991111:synthetic-pairing-fixture"


def update_for(chat_id: int, text: str, *, chat_type: str = "private", sender_id: int | None = None):
    chat = SimpleNamespace(id=chat_id, type=chat_type)
    user = SimpleNamespace(id=sender_id or chat_id, username="fixture_owner", is_bot=False)
    message = SimpleNamespace(
        chat_id=chat_id, chat=chat, message_id=15, text=text, reply_text=AsyncMock(),
    )
    return SimpleNamespace(message=message, effective_chat=chat, effective_user=user)


def pending_link(directory: Path, *, target: str = "@fixture_owner", lifetime: float = 240) -> dict:
    state = {
        "state": "pending", "requestId": str(uuid4()), "botId": BOT_ID,
        "target": target, "expires": time.time() + lifetime,
    }
    write_link(directory, state)
    return state


def write_link(directory: Path, state: dict):
    (directory / "telegram-link.json").write_text(json.dumps(state))


def callback_for(update, data: str):
    query = SimpleNamespace(data=data, answer=AsyncMock())
    return SimpleNamespace(callback_query=query, effective_chat=update.effective_chat,
                           effective_user=update.effective_user)


def telegram_update(app, chat_id: int, text: str, *, callback: str | None = None,
                    chat_type: str = "private", sender_id: int | None = None, is_bot: bool = False):
    chat = {"id": chat_id, "type": chat_type}
    user = {"id": sender_id or chat_id, "first_name": "Fixture", "username": "fixture_owner", "is_bot": is_bot}
    message = {"message_id": 15, "date": 0, "chat": chat, "from": user, "text": text}
    if text == "/pair":
        message["entities"] = [{"offset": 0, "length": 5, "type": "bot_command"}]
    payload = {"message": message} if callback is None else {
        "callback_query": {"id": "synthetic", "chat_instance": "fixture", "from": user,
                           "message": message, "data": callback},
    }
    return Update.de_json({"update_id": 1, **payload}, app.bot)


def _check_mapping_log() -> None:
    """A library may log ``"%(name)s", {...}``. It must still format, without the token (HEA-522)."""
    record = logging.makeLogRecord({"msg": "parsed %(name)s in %(ms)d ms", "args": {"name": f"bot{TOKEN}", "ms": 5}})
    telegram._SecretLogFilter((TOKEN,)).filter(record)
    assert record.getMessage().endswith("in 5 ms") and TOKEN not in record.getMessage()


async def run_pairing_fixture(directory: Path, fixture: dict, prompt: str) -> str:
    owner, stranger = fixture["owner_chat"], fixture["unknown_chat"]
    settings = HearthSettings(
        ollama_base_url="http://127.0.0.1:11434/v1", ollama_model="qwen4:35b-a3b",
        ollama_num_ctx=4096, ollama_api_key="ollama", ollama_keep_alive="30m",
        ollama_preload_on_startup=False, ollama_reasoning_effort=None, data_dir=directory,
        telegram_allowed_chat_ids=(stranger,), telegram_allow_unrestricted=True,
    )
    bot = {"id": BOT_ID, "username": "synthetic_hearth_bot", "first_name": "Fixture Bot", "is_bot": True}
    sent, answers = [], []
    assistant = AsyncMock(return_value=fixture["assistant_reply"])

    async def bot_api(_request, url, method, request_data=None, **timeouts):
        endpoint = url.rsplit("/", 1)[-1]
        params = request_data.parameters if request_data else {}
        result = True
        if endpoint == "getMe":
            result = bot
        elif endpoint == "sendMessage":
            sent.append(params)
            result = {"message_id": len(sent), "date": 0, "chat": {"id": params["chat_id"], "type": "private"}}
        elif endpoint == "answerCallbackQuery":
            answers.append(params["text"])
        else:
            assert endpoint == "setMyCommands", endpoint
        return 200, json.dumps({"ok": True, "result": result}).encode()

    ready = directory / "telegram-link-bot.json"
    ready.write_text('{"botId":1,"username":"stale_bot"}')

    async def start_polling(_updater, **kwargs):
        assert not ready.exists()

    with patch.dict(os.environ, {"HEARTH_NB_TELEGRAM_PAIRING": "0"}):
        legacy = telegram.build_telegram_channel(settings, TOKEN)
        assert legacy.is_allowed(str(stranger)) and not legacy.is_allowed(str(owner))

    with (
        patch.dict(os.environ, {"HEARTH_NB_TELEGRAM_PAIRING": fixture.get("flag_value", "1")}),
        patch.object(telegram, "chat", assistant),
        patch.object(HTTPXRequest, "do_request", bot_api),
        patch.object(Updater, "start_polling", start_polling),
        patch.object(Updater, "stop", AsyncMock()),
    ):
        telegram.install_log_redaction(TOKEN)
        _check_mapping_log()
        channel = telegram.build_telegram_channel(settings, TOKEN)
        try:
            await channel._start_app()
            assert json.loads(ready.read_text()) == {"botId": BOT_ID, "username": bot["username"]}
            return await _exercise_link(channel, settings, owner, stranger, prompt, sent, answers, assistant)
        finally:
            await channel.stop()
            assert not ready.exists()


async def _exercise_link(channel, settings, owner, stranger, prompt, sent, answers, assistant):
    directory = settings.data_dir

    async def update(chat_id, text=prompt, **kwargs):
        await channel._app.process_update(telegram_update(channel._app, chat_id, text, **kwargs))

    async def dispatch():
        return await telegram.dispatch_inbound_once(channel, settings, TOKEN)

    async def challenge():
        await update(owner, "/pair")
        request = sent.pop()
        assert request["chat_id"] == owner
        code = request["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        assert code not in request["text"]
        return code

    await update(stranger)
    await update(owner)
    assert not await dispatch()
    assistant.assert_not_awaited()
    assert not sent

    state = pending_link(directory, target=str(owner))
    await update(stranger, "/pair")
    assert not sent
    code = await challenge()
    for chat_id, value in ((owner, code + "x"), (stranger, code)):
        await update(chat_id, callback=value)
    write_link(directory, dict(state, expires=0))
    await update(owner, callback=code)
    assert answers == ["This link is invalid or expired."] * 3
    assert not (directory / "telegram-link-receipt.json").exists()

    state = pending_link(directory, target=str(owner))
    code = await challenge()
    await update(owner, callback=code)
    await update(owner, callback=code)
    assert answers[-2:] == ["Chat confirmed. Finish linking on your Mac.", "This link is invalid or expired."]
    await update(owner)
    assert not await dispatch()

    # Match the approved state written by the Mac's explicit approval action.
    write_link(directory, dict(state, state="approved", chatId=owner))
    await update(stranger)
    await update(owner, chat_type="group")
    await update(owner, sender_id=stranger)
    await update(owner, is_bot=True)
    assert not await dispatch()
    await update(owner)
    assert await dispatch()
    assistant.assert_awaited_once()
    assert assistant.await_args.args == (prompt,)
    assert assistant.await_args.kwargs["chat_id"] == str(owner)
    assert assistant.await_args.kwargs["user_id"] == str(owner)
    assert assistant.await_args.kwargs["settings"] is settings
    assert [(message["chat_id"], message["text"]) for message in sent] == [(owner, assistant.return_value)]
    assert code not in (directory / "telegram-link-receipt.json").read_text()
    assert code not in (directory / "telegram-link.json").read_text()

    async def disconnect_during_turn(*args, **kwargs):
        (directory / "telegram-link.json").unlink()
        return "This reply must never reach Telegram."

    assistant.side_effect = disconnect_during_turn
    await update(owner)
    await update(owner)
    assert await dispatch()
    assert await dispatch()
    assert assistant.await_count == 2
    await update(owner)
    assert not await dispatch()
    await channel.send(OutboundMessage(channel="telegram", chat_id=str(owner), content="Proactive fixture reply."))
    assert len(sent) == 1

    # An outbound send can already be waiting for the adapter to become ready.
    write_link(directory, dict(state, state="approved", chatId=owner))
    channel._app_ready.clear()
    channel._running = True
    waiting = asyncio.create_task(channel.send(
        OutboundMessage(channel="telegram", chat_id=str(owner), content="Queued fixture reply."),
    ))
    await asyncio.sleep(0)
    assert not waiting.done()
    (directory / "telegram-link.json").unlink()
    channel._app_ready.set()
    await waiting
    assert len(sent) == 1
    return sent[0]["text"]
