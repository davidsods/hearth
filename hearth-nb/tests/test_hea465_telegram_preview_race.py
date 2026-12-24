"""HEA-465: superseded previews are not resent, and unseen ones are never quoted."""

import asyncio
from contextvars import Context
from unittest.mock import AsyncMock

import pytest
from telegram.error import RetryAfter

from test_hea457_telegram_approval_id_bind import (
    CHAT_ID, USER_ID, approval_setup, bot_channel, request_note, run_async, telegram,
)


@pytest.mark.parametrize("superseded", [True, False])
@run_async
async def test_preview_is_rechecked_before_each_retry(approval_setup, superseded):
    settings, gate, _store = approval_setup
    channel, send_message = bot_channel(settings)
    channel._app_ready.set()
    first = request_note(gate, "Original preview")
    attempts = 0

    async def flood_once(**_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            if superseded:
                request_note(gate, "Newer preview")
            raise RetryAfter(0)
        return AsyncMock(message_id=51)

    send_message.side_effect = flood_once
    token = telegram._TELEGRAM_DELIVERY_GATE.set(gate)
    preview = telegram._PREVIEW_APPROVAL_ID.set(first.action_id)
    try:
        await channel._send_text(int(CHAT_ID), "**Preview** to approve")
    finally:
        telegram._PREVIEW_APPROVAL_ID.reset(preview)
        telegram._TELEGRAM_DELIVERY_GATE.reset(token)

    assert attempts == (1 if superseded else 2)


@pytest.mark.parametrize("text", ["what is two plus two?", "yes", "no"])
@run_async
async def test_unrelated_turn_never_sees_a_concurrent_notes_preview(approval_setup, monkeypatch, text):
    settings, gate, _store = approval_setup
    channel, send_message = bot_channel(settings)
    channel._app_ready.set()

    async def insert(*_args, **_kwargs):
        await asyncio.create_task(
            asyncio.to_thread(request_note, gate, "Unseen preview"), context=Context(),
        )

    monkeypatch.setattr(telegram, "ensure_reminder_delivery", insert)
    await telegram.deliver_turn(channel, settings, "", telegram.InboundMessage(
        channel="telegram", chat_id=CHAT_ID, sender_id=USER_ID, content=text, metadata={"message_id": 1},
    ))

    for call in send_message.await_args_list:
        assert "Unseen preview" not in call.kwargs["text"]
        assert call.kwargs.get("reply_markup") is None
    pending = gate.get_pending(CHAT_ID)
    assert pending is not None and pending.payload["title"] == "Unseen preview"
    assert not pending.payload.get("confirm_delivered_at")
