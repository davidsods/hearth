"""WhatsApp Business Cloud API client (Graph API)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

GRAPH_API_VERSION = "v21.0"
DEFAULT_GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_API_VERSION}"


@dataclass(frozen=True, slots=True)
class WhatsAppCredentials:
    access_token: str
    phone_number_id: str
    graph_base_url: str = DEFAULT_GRAPH_BASE


class WhatsAppCloudClient:
    """Minimal Graph API wrapper for send + webhook payload parsing."""

    def __init__(self, credentials: WhatsAppCredentials) -> None:
        self._credentials = credentials

    def _messages_url(self) -> str:
        return (
            f"{self._credentials.graph_base_url.rstrip('/')}/"
            f"{self._credentials.phone_number_id}/messages"
        )

    async def send_text(self, to_wa_id: str, body: str) -> dict[str, Any]:
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_wa_id,
            "type": "text",
            "text": {"preview_url": False, "body": body},
        }
        headers = {
            "Authorization": f"Bearer {self._credentials.access_token}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                self._messages_url(),
                json=payload,
                headers=headers,
            )
            response.raise_for_status()
            return response.json()

    @staticmethod
    def parse_inbound_webhook(body: dict[str, Any]) -> list[dict[str, str]]:
        """
        Extract text messages from a Cloud API webhook payload.

        Returns list of {"sender_id", "text", "message_id"} dicts.
        """
        results: list[dict[str, str]] = []
        for entry in body.get("entry", []) or []:
            for change in entry.get("changes", []) or []:
                value = change.get("value", {}) or {}
                for message in value.get("messages", []) or []:
                    if message.get("type") != "text":
                        continue
                    text_block = message.get("text") or {}
                    body_text = text_block.get("body")
                    sender = message.get("from")
                    if sender and body_text:
                        results.append(
                            {
                                "sender_id": str(sender),
                                "text": str(body_text),
                                "message_id": str(message.get("id", "")),
                            }
                        )
        return results