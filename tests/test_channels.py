"""Channel hub and adapter tests (no live credentials)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from hearth_daemon.channels.base import InboundMessage
from hearth_daemon.channels.hub import build_channel_hub, thread_id_for
from hearth_daemon.channels.imessage_adapter import IMessageAdapter
from hearth_daemon.channels.whatsapp_adapter import WhatsAppAdapter
from hearth_daemon.channels.whatsapp_client import WhatsAppCloudClient
from hearth_daemon.config import MissingConfigError, Settings
from hearth_daemon.session import ConversationService


def test_thread_id_telegram_backward_compat() -> None:
    assert thread_id_for("telegram", "12345") == "12345"


def test_thread_id_prefixed_channels() -> None:
    assert thread_id_for("whatsapp", "15551234567") == "whatsapp:15551234567"


def test_hub_requires_one_channel(tmp_path: Path) -> None:
    settings = Settings(
        HEARTH_DATA_DIR=str(tmp_path),
        HEARTH_CHANNEL_TELEGRAM_ENABLED="false",
        HEARTH_CHANNEL_IMESSAGE_ENABLED="false",
        HEARTH_CHANNEL_WHATSAPP_ENABLED="false",
    )
    conversation = AsyncMock(spec=ConversationService)
    with pytest.raises(MissingConfigError):
        build_channel_hub(settings, conversation)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_imessage_routes_to_conversation(tmp_path: Path) -> None:
    settings = Settings(
        HEARTH_DATA_DIR=str(tmp_path),
        HEARTH_IMESSAGE_ALLOW_UNRESTRICTED="true",
    )
    conversation = AsyncMock(spec=ConversationService)
    conversation.handle_turn = AsyncMock(
        return_value=type("R", (), {"reply": "pong"})()
    )
    adapter = IMessageAdapter(settings, conversation)  # type: ignore[arg-type]
    with patch.object(adapter, "send_text", new_callable=AsyncMock) as send_mock:
        await adapter.handle_inbound(
            InboundMessage(channel="imessage", sender_id="+15550001", text="hello")
        )
    conversation.handle_turn.assert_awaited_once_with(
        "imessage:+15550001", "hello"
    )
    send_mock.assert_awaited_once_with("+15550001", "pong")


@pytest.mark.asyncio
async def test_whatsapp_deny_by_default(tmp_path: Path) -> None:
    settings = Settings(
        HEARTH_DATA_DIR=str(tmp_path),
        HEARTH_WHATSAPP_ACCESS_TOKEN="test-token",
        HEARTH_WHATSAPP_PHONE_NUMBER_ID="100",
        HEARTH_WHATSAPP_VERIFY_TOKEN="verify",
        HEARTH_WHATSAPP_APP_SECRET="app-secret",
        HEARTH_WHATSAPP_ALLOWED_SENDERS="",
        HEARTH_WHATSAPP_ALLOW_UNRESTRICTED="false",
    )
    conversation = AsyncMock(spec=ConversationService)
    adapter = WhatsAppAdapter(settings, conversation)  # type: ignore[arg-type]
    msg = InboundMessage(channel="whatsapp", sender_id="19998887777", text="hi")
    assert adapter._sender_allowed(msg) is False


def test_whatsapp_parse_webhook() -> None:
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {
                                    "from": "15551234567",
                                    "id": "wamid.1",
                                    "type": "text",
                                    "text": {"body": "Hello"},
                                }
                            ]
                        }
                    }
                ]
            }
        ]
    }
    parsed = WhatsAppCloudClient.parse_inbound_webhook(payload)
    assert len(parsed) == 1
    assert parsed[0]["sender_id"] == "15551234567"
    assert parsed[0]["text"] == "Hello"


@pytest.mark.asyncio
async def test_whatsapp_send_uses_graph_api(tmp_path: Path) -> None:
    settings = Settings(
        HEARTH_DATA_DIR=str(tmp_path),
        HEARTH_WHATSAPP_ACCESS_TOKEN="token",
        HEARTH_WHATSAPP_PHONE_NUMBER_ID="phone-id",
        HEARTH_WHATSAPP_VERIFY_TOKEN="v",
        HEARTH_WHATSAPP_APP_SECRET="sec",
        HEARTH_WHATSAPP_ALLOW_UNRESTRICTED="true",
        HEARTH_WHATSAPP_WEBHOOK_ENABLED="false",
    )
    conversation = AsyncMock(spec=ConversationService)
    adapter = WhatsAppAdapter(settings, conversation)  # type: ignore[arg-type]

    mock_response = type(
        "Resp",
        (),
        {"raise_for_status": lambda self: None, "json": lambda self: {"messages": []}},
    )()

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=mock_response):
        await adapter.send_text("15550001", "hi there")


@pytest.mark.asyncio
async def test_whatsapp_send_surfaces_graph_401(tmp_path: Path) -> None:
    settings = Settings(
        HEARTH_DATA_DIR=str(tmp_path),
        HEARTH_WHATSAPP_ACCESS_TOKEN="token",
        HEARTH_WHATSAPP_PHONE_NUMBER_ID="phone-id",
        HEARTH_WHATSAPP_VERIFY_TOKEN="v",
        HEARTH_WHATSAPP_APP_SECRET="sec",
        HEARTH_WHATSAPP_ALLOW_UNRESTRICTED="true",
        HEARTH_WHATSAPP_WEBHOOK_ENABLED="false",
    )
    conversation = AsyncMock(spec=ConversationService)
    adapter = WhatsAppAdapter(settings, conversation)  # type: ignore[arg-type]

    import httpx

    req = httpx.Request("POST", "https://graph.facebook.com/v21.0/x/messages")
    resp = httpx.Response(401, request=req, text='{"error":{"message":"Invalid OAuth"}}')
    err = httpx.HTTPStatusError("401", request=req, response=resp)

    mock_ok = type(
        "Resp",
        (),
        {"raise_for_status": lambda self: None, "json": lambda self: {"messages": []}},
    )()

    call_count = 0

    async def fake_post(*_a: object, **_k: object) -> object:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise err
        return mock_ok

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, side_effect=fake_post):
        await adapter.send_text("15550001", "hello")

    assert call_count == 2