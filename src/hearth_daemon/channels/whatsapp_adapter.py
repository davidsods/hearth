"""WhatsApp Business Cloud API adapter (loopback webhook + Graph send)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from hearth_daemon import PRODUCT_NAME
from hearth_daemon.channels.base import ChannelAdapter, InboundMessage
from hearth_daemon.channels.whatsapp_client import (
    WhatsAppCloudClient,
    WhatsAppCredentials,
    WhatsAppSendError,
)
from hearth_daemon.channels.whatsapp_webhook import WhatsAppWebhookServer
from hearth_daemon.config import Settings
from hearth_daemon.session import ConversationService

logger = logging.getLogger(__name__)


class WhatsAppAdapter(ChannelAdapter):
    name = "whatsapp"

    def __init__(self, settings: Settings, conversation: ConversationService) -> None:
        super().__init__(settings, conversation)
        creds = WhatsAppCredentials(
            access_token=settings.require_whatsapp_access_token(),
            phone_number_id=settings.require_whatsapp_phone_number_id(),
            graph_base_url=settings.whatsapp_graph_base_url,
        )
        self._client = WhatsAppCloudClient(creds)
        self._webhook: WhatsAppWebhookServer | None = None
        self._inject_queue: asyncio.Queue[InboundMessage] | None = None

    def _sender_allowed(self, message: InboundMessage) -> bool:
        allowed = self.settings.whatsapp_allowed_senders
        if allowed:
            return message.sender_id in allowed
        return self.settings.whatsapp_allow_unrestricted

    def _deny_message(self, channel: str) -> str:
        return (
            f"{PRODUCT_NAME} is not enabled for this WhatsApp sender. "
            "Add the phone number to HEARTH_WHATSAPP_ALLOWED_SENDERS."
        )

    async def start(self) -> None:
        self._inject_queue = asyncio.Queue()
        if self.settings.whatsapp_webhook_enabled:
            verify = self.settings.require_whatsapp_verify_token()
            app_secret = self.settings.require_whatsapp_app_secret()
            self._webhook = WhatsAppWebhookServer(
                host=self.settings.whatsapp_webhook_host,
                port=self.settings.whatsapp_webhook_port,
                verify_token=verify,
                app_secret=app_secret,
                on_body=self._on_webhook_body,
                path=self.settings.whatsapp_webhook_path,
            )
            await self._webhook.start()
        else:
            logger.warning(
                "WhatsApp webhook disabled (HEARTH_WHATSAPP_WEBHOOK_ENABLED=false). "
                "Inbound messages will only arrive via inject_inbound() — enable webhook for production."
            )

    async def stop(self) -> None:
        if self._webhook is not None:
            await self._webhook.stop()
            self._webhook = None

    async def inject_inbound(self, message: InboundMessage) -> None:
        """Test hook simulating a webhook delivery."""
        await self.handle_inbound(message)

    async def _on_webhook_body(self, payload: dict[str, Any]) -> None:
        for item in WhatsAppCloudClient.parse_inbound_webhook(payload):
            inbound = InboundMessage(
                channel="whatsapp",
                sender_id=item["sender_id"],
                text=item["text"],
                raw={"message_id": item.get("message_id")},
            )
            await self.handle_inbound(inbound)

    async def send_text(self, sender_id: str, text: str) -> None:
        try:
            await self._client.send_text(sender_id, text)
        except WhatsAppSendError as exc:
            logger.warning("WhatsApp send failed for sender_id=%s: %s", sender_id, exc)
            try:
                await self._client.send_text(sender_id, exc.user_message)
            except WhatsAppSendError:
                logger.warning(
                    "Could not deliver WhatsApp error notice to sender_id=%s", sender_id
                )
            except Exception:
                logger.exception("Could not deliver WhatsApp error notice to sender_id=%s", sender_id)
        except Exception:
            logger.exception("WhatsApp send failed for sender_id=%s", sender_id)


def build_whatsapp_adapter(
    settings: Settings, conversation: ConversationService
) -> WhatsAppAdapter:
    settings.require_whatsapp_enabled_config()
    return WhatsAppAdapter(settings, conversation)