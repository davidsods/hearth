"""Telegram allowlist behavior (no credentials)."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from hearth_daemon.channels.base import InboundMessage
from hearth_daemon.channels.telegram_adapter import TelegramAdapter
from hearth_daemon.config import Settings


@pytest.mark.asyncio
async def test_telegram_unauthorized_sender_is_silent(tmp_path) -> None:
    settings = Settings(
        HEARTH_DATA_DIR=str(tmp_path),
        HEARTH_TELEGRAM_BOT_TOKEN="9000000001:AAFakeTokenForUnitTestOnlyxxxxxxx",
        HEARTH_TELEGRAM_ALLOWED_CHAT_IDS="111",
        HEARTH_TELEGRAM_ALLOW_UNRESTRICTED="false",
    )
    conversation = AsyncMock()
    adapter = TelegramAdapter(settings, conversation)  # type: ignore[arg-type]
    with patch.object(adapter, "send_text", new_callable=AsyncMock) as send_mock:
        await adapter.handle_inbound(
            InboundMessage(channel="telegram", sender_id="999999", text="hello")
        )
        send_mock.assert_not_awaited()
        conversation.handle_turn.assert_not_awaited()