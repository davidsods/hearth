"""WhatsApp Business Cloud API client (Graph API)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

GRAPH_API_VERSION = "v21.0"
DEFAULT_GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_API_VERSION}"


class WhatsAppSendError(RuntimeError):
    """Graph API send failure with a short user-facing explanation."""

    def __init__(self, user_message: str, *, detail: str | None = None) -> None:
        super().__init__(detail or user_message)
        self.user_message = user_message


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
            try:
                response = await client.post(
                    self._messages_url(),
                    json=payload,
                    headers=headers,
                )
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                user_msg = _user_message_for_graph_error(exc)
                logger.warning(
                    "WhatsApp Graph send failed status=%s body=%s",
                    exc.response.status_code,
                    exc.response.text[:500],
                )
                raise WhatsAppSendError(user_msg, detail=exc.response.text) from exc
            except httpx.RequestError as exc:
                raise WhatsAppSendError(
                    "Could not reach Meta's servers. Check internet connection and try again.",
                    detail=str(exc),
                ) from exc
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


def _user_message_for_graph_error(exc: httpx.HTTPStatusError) -> str:
    status = exc.response.status_code
    if status == 401:
        return (
            "WhatsApp access token is invalid or expired. "
            "Generate a new token in Meta Business settings and update HEARTH_WHATSAPP_ACCESS_TOKEN."
        )
    if status == 403:
        return (
            "WhatsApp API denied this send (permissions or policy). "
            "Confirm the app has whatsapp_business_messaging and the recipient opted in."
        )
    if status == 404:
        return (
            "WhatsApp phone number ID not found. "
            "Check HEARTH_WHATSAPP_PHONE_NUMBER_ID in Meta → WhatsApp → API setup."
        )
    if status == 429:
        return "Meta rate-limited WhatsApp sends. Wait a moment and try again."
    if status >= 500:
        return "Meta's WhatsApp service had a temporary error. Try again in a few minutes."
    try:
        body = exc.response.json()
        err = body.get("error", {}) if isinstance(body, dict) else {}
        fb_msg = err.get("message")
        if fb_msg:
            return f"WhatsApp could not send your message: {fb_msg}"
    except Exception:
        pass
    return "WhatsApp could not send your message. Check Hearth logs and Meta dashboard alerts."