"""WhatsApp loopback webhook verification."""

from __future__ import annotations

import asyncio

import pytest

from hearth_daemon.channels.whatsapp_webhook import WhatsAppWebhookServer


@pytest.mark.asyncio
async def test_webhook_verify_challenge() -> None:
    received: list[dict] = []

    async def on_body(payload: dict) -> None:
        received.append(payload)

    server = WhatsAppWebhookServer(
        host="127.0.0.1",
        port=0,
        verify_token="my-secret",
        on_body=on_body,
        path="/webhook",
    )
    await server.start()
    assert server._server is not None
    sockets = server._server.sockets
    assert sockets
    port = sockets[0].getsockname()[1]

    async def _get_verify() -> str:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        req = (
            "GET /webhook?hub.mode=subscribe&hub.verify_token=my-secret&hub.challenge=abc123 "
            "HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
        )
        writer.write(req.encode())
        await writer.drain()
        data = await reader.read()
        writer.close()
        await writer.wait_closed()
        body = data.decode()
        assert "abc123" in body
        return body

    await _get_verify()
    await server.stop()