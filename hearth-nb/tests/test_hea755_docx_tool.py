"""The Telegram preview binds the Word save to one reply and one path."""

import asyncio
import json
from dataclasses import replace
from itertools import count
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from docx import Document

from hearth_nb.app import load_settings
from hearth_nb.channels.telegram import accept_telegram_update, build_telegram_channel, deliver_turn


def test_word_save_requires_a_reply_to_the_current_path(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "synthetic-local")
    monkeypatch.setenv("HEARTH_NB_CREATE_DOCUMENT_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_SAVE_WORD_DOCUMENT_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_TELEGRAM_PAIRING", "0")
    folder = tmp_path / "Documents"
    folder.mkdir()
    original = folder / "Fixture-Plan.docx"
    original.write_bytes(b"existing file")
    token = "123456789:AAFakeTelegramTokenValue_abcdefghijk"
    settings = replace(load_settings(), telegram_allowed_chat_ids=(42,), telegram_allow_unrestricted=False)
    sent = {}
    ids = count(100)

    async def send_message(*, text, **_kwargs):
        message_id = next(ids)
        sent[message_id] = text
        return NS(message_id=message_id)

    async def scenario():
        channel = build_telegram_channel(settings, token)
        channel._app = NS(bot=NS(send_message=send_message, send_document=AsyncMock()))
        channel._app_ready.set()
        chat = NS(id=42, type="private")
        user = NS(id=42, is_bot=False, username=None, first_name="Fixture")

        async def turn(text, message_id, reply=None):
            message = NS(text=text, chat_id=42, chat=chat, message_id=message_id, from_user=user)
            if reply is not None:
                message.reply_to_message = NS(chat_id=42, message_id=reply)
            await accept_telegram_update(channel, NS(message=message, effective_chat=chat, effective_user=user))
            await deliver_turn(channel, settings, token, channel.bus.inbound.get_nowait())
            return next(reversed(sent), None)

        preview = await turn("Create a Word document titled Fixture Plan: # Setup", 1)
        first = folder / "Fixture-Plan-2.docx"
        assert preview is not None and first.as_posix() in sent[preview]
        assert list(folder.iterdir()) == [original]
        unbound = await turn("Yes", 101)
        assert "reply directly" in sent[unbound].lower()
        assert list(folder.iterdir()) == [original]
        first.write_bytes(b"arrived after the preview")
        updated = await turn("Yes", 103, preview)
        second = folder / "Fixture-Plan-3.docx"
        assert second.as_posix() in sent[updated]
        assert "already taken" in sent[updated]
        assert set(folder.iterdir()) == {original, first}
        rejected = await turn("Yes", 105, preview)
        assert "reply directly" in sent[rejected].lower()
        assert set(folder.iterdir()) == {original, first}
        saved = await turn("Yes", 107, updated)
        assert "Saved" in sent[saved] and second.as_posix() in sent[saved]
        assert set(folder.iterdir()) == {original, first, second}
        assert Document(second).core_properties.title == "Fixture Plan"
        assert original.read_bytes() == b"existing file"
        assert first.read_bytes() == b"arrived after the preview"

    decision = {"action": "create", "document": {
        "title": "Fixture Plan", "format": "docx", "content_markdown": "# Setup",
    }}
    payload = json.dumps({"message": {"content": json.dumps(decision)}}).encode()
    with patch("http.client.HTTPConnection") as connection:
        connection.return_value.getresponse.return_value = NS(status=200, read=lambda _: payload)
        asyncio.run(scenario())
