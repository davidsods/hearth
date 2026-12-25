"""HEA-87 regression: text messages carry ``photo == ()`` in python-telegram-bot.

With photos on, a plain text message must reach the normal text path, not the
photo handler (which replied "I could not download that image").
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from hearth_nb.channels.telegram import HearthTelegramChannel


def _channel(calls: dict[str, list]) -> HearthTelegramChannel:
    ch = object.__new__(HearthTelegramChannel)
    ch._configured_allowed = (42,)
    ch._unrestricted = False

    async def _photo(message, chat_id, photo):
        calls["photo"].append(photo)

    async def _handle(**kwargs):
        calls["text"].append(kwargs["content"])
        return True

    ch._process_inbound_photo = _photo  # type: ignore[method-assign]
    ch._handle_message = _handle  # type: ignore[method-assign]
    return ch


def _update(text: str | None, photo):
    message = SimpleNamespace(
        chat=SimpleNamespace(id=42, type="private"),
        chat_id=42,
        message_id=7,
        photo=photo,
        document=None,
        voice=None,
        text=text,
        caption=None,
        reply_to_message=None,
    )
    return SimpleNamespace(message=message, effective_user=SimpleNamespace(id=42))


@pytest.mark.parametrize("flag", ["1", None])
def test_text_with_empty_photo_tuple_goes_to_text_path(monkeypatch, flag):
    if flag is None:
        monkeypatch.delenv("HEARTH_NB_PHOTOS_ENABLED", raising=False)
    else:
        monkeypatch.setenv("HEARTH_NB_PHOTOS_ENABLED", flag)
    calls: dict[str, list] = {"photo": [], "text": []}
    ch = _channel(calls)
    asyncio.run(ch._process_message_update(_update("what is 17 * 23?", ())))
    assert calls["photo"] == []
    assert calls["text"] == ["what is 17 * 23?"]


def test_real_photo_still_routes_to_photo_handler(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_PHOTOS_ENABLED", "1")
    calls: dict[str, list] = {"photo": [], "text": []}
    ch = _channel(calls)
    sizes = (SimpleNamespace(file_id="abc", file_size=10),)
    asyncio.run(ch._process_message_update(_update(None, sizes)))
    assert calls["photo"] == [sizes]
    assert calls["text"] == []
