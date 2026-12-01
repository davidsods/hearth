"""WhatsApp loopback webhook verification and signature checks."""

from __future__ import annotations

import asyncio
import hashlib
import hmac

import pytest

from hearth_daemon.channels.whatsapp_webhook import WhatsAppWebhookServer, verify_meta_signature


def test_verify_meta_signature_roundtrip() -> None:
    secret = "super-secret"
    body = b'{"object":"whatsapp_business_account"}'
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    header = f"sha256={digest}"
    assert verify_meta_signature(secret, body, header)
    assert not verify_meta_signature(secret, body, "sha256=deadbeef")
    assert not verify_meta_signature(secret, body, None)


@pytest.mark.asyncio
async def test_webhook_verify_challenge() -> None:
    received: list[dict] = []

    async def on_body(payload: dict) -> None:
        received.append(payload)

    server = WhatsAppWebhookServer(
        host="127.0.0.1",
        port=0,
        verify_token="my-secret",
        app_secret="app-sec",
        on_body=on_body,
        path="/webhook",
    )
    await server.start()
    assert server._server is not None
    sockets = server._server.sockets
    assert sockets
    port = sockets[0].getsockname()[1]

    async def _raw_request(request: str) -> str:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(request.encode())
        await writer.drain()
        data = await reader.read()
        writer.close()
        await writer.wait_closed()
        return data.decode()

    body = await _raw_request(
        "GET /webhook?hub.mode=subscribe&hub.verify_token=my-secret&hub.challenge=abc123 "
        "HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
    )
    assert "abc123" in body
    assert "403" not in body.split("\r\n", 1)[0]

    bad = await _raw_request(
        "GET /webhook?hub.mode=subscribe&hub.verify_token=wrong&hub.challenge=abc123 "
        "HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
    )
    assert "403" in bad.split("\r\n", 1)[0]

    await server.stop()


@pytest.mark.asyncio
async def test_webhook_post_requires_valid_signature() -> None:
    received: list[dict] = []

    async def on_body(payload: dict) -> None:
        received.append(payload)

    secret = "app-sec"
    server = WhatsAppWebhookServer(
        host="127.0.0.1",
        port=0,
        verify_token="v",
        app_secret=secret,
        on_body=on_body,
        path="/webhook",
    )
    await server.start()
    port = server._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    raw_json = b'{"entry":[]}'
    digest = hmac.new(secret.encode(), raw_json, hashlib.sha256).hexdigest()

    async def _post(sig: str | None) -> str:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        lines = [
            "POST /webhook HTTP/1.1",
            "Host: localhost",
            f"Content-Length: {len(raw_json)}",
        ]
        if sig is not None:
            lines.append(f"X-Hub-Signature-256: {sig}")
        lines.extend(["Connection: close", "", raw_json.decode()])
        writer.write("\r\n".join(lines).encode())
        await writer.drain()
        data = await reader.read()
        writer.close()
        await writer.wait_closed()
        return data.decode()

    denied = await _post("sha256=bad")
    assert "401" in denied.split("\r\n", 1)[0]
    assert not received

    ok = await _post(f"sha256={digest}")
    assert "200" in ok.split("\r\n", 1)[0]
    assert len(received) == 1

    await server.stop()