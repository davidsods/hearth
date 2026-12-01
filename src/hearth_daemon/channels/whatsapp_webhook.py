"""Loopback-only HTTP webhook for WhatsApp Cloud API verification + inbound events."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger(__name__)

OnWebhookBody = Callable[[dict[str, Any]], Awaitable[None]]


class WhatsAppWebhookServer:
    """
    Minimal async HTTP server bound to loopback by default.

  Meta delivers webhooks via HTTPS; production needs a tunnel or reverse proxy
  forwarding to this port. See docs/whatsapp-setup.md.
    """

    def __init__(
        self,
        *,
        host: str,
        port: int,
        verify_token: str,
        on_body: OnWebhookBody,
        path: str = "/webhook",
    ) -> None:
        self._host = host
        self._port = port
        self._verify_token = verify_token
        self._on_body = on_body
        self._path = path if path.startswith("/") else f"/{path}"
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self._host,
            port=self._port,
        )
        logger.info(
            "WhatsApp webhook listening on http://%s:%s%s (loopback only)",
            self._host,
            self._port,
            self._path,
        )

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            request_line = (await reader.readline()).decode("utf-8", errors="replace").strip()
            if not request_line:
                return
            parts = request_line.split()
            method = parts[0].upper() if parts else "GET"
            target = parts[1] if len(parts) > 1 else "/"

            headers: dict[str, str] = {}
            while True:
                line = (await reader.readline()).decode("utf-8", errors="replace").strip()
                if not line:
                    break
                if ":" in line:
                    key, value = line.split(":", 1)
                    headers[key.strip().lower()] = value.strip()

            content_length = int(headers.get("content-length", "0") or "0")
            body_bytes = b""
            if content_length > 0:
                body_bytes = await reader.readexactly(content_length)

            parsed = urlparse(target)
            if parsed.path != self._path:
                await self._respond(writer, 404, "Not Found")
                return

            if method == "GET":
                params = parse_qs(parsed.query)
                mode = (params.get("hub.mode") or [""])[0]
                token = (params.get("hub.verify_token") or [""])[0]
                challenge = (params.get("hub.challenge") or [""])[0]
                if mode == "subscribe" and token == self._verify_token and challenge:
                    await self._respond(writer, 200, challenge, content_type="text/plain")
                else:
                    await self._respond(writer, 403, "Forbidden")
                return

            if method == "POST":
                try:
                    payload = json.loads(body_bytes.decode("utf-8") or "{}")
                except json.JSONDecodeError:
                    await self._respond(writer, 400, "Invalid JSON")
                    return
                await self._on_body(payload)
                await self._respond(writer, 200, "EVENT_RECEIVED", content_type="text/plain")
                return

            await self._respond(writer, 405, "Method Not Allowed")
        except Exception:
            logger.exception("WhatsApp webhook handler error")
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _respond(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        body: str,
        *,
        content_type: str = "text/plain; charset=utf-8",
    ) -> None:
        reason = {200: "OK", 403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed", 400: "Bad Request"}.get(
            status,
            "OK",
        )
        encoded = body.encode("utf-8")
        header = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(encoded)}\r\n"
            f"Connection: close\r\n\r\n"
        )
        writer.write(header.encode("utf-8") + encoded)
        await writer.drain()