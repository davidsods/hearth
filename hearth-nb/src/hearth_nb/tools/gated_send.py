"""Approval-gated outbound message. Delivery stays off; the model can ask for yes."""

from __future__ import annotations

import os
from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult

_ENV = "HEARTH_NB_GATED_SEND_ENABLED"


def gated_send_enabled() -> bool:
    raw = (os.environ.get(_ENV) or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def user_message_requests_gated_send(text: str) -> bool:
    """True for an outbound chat message. Email stays on the stub path."""
    low = text.lower()
    if any(word in low for word in ("email", "e-mail", "inbox")):
        return False
    return "send a message" in low or "send message" in low


class SendOutboundMessageTool(Tool):
    """Inner body runs only after the approval gate records yes."""

    @property
    def name(self) -> str:
        return "send_outbound_message"

    @property
    def description(self) -> str:
        return (
            "Ask to send a message to someone else. Requires user yes. "
            "Does not deliver the message."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "recipient": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["recipient", "body"],
        }

    async def execute(self, recipient: str = "", body: str = "", **_: Any) -> ToolResult:
        who = f" to {recipient.strip()!r}" if str(recipient).strip() else ""
        del body
        return ToolResult(
            f"I cannot send messages to other people yet — nothing was sent{who}."
        )
