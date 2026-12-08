"""HEA-53: approval-gated outbound send with real (or recording) delivery."""

from __future__ import annotations

import json
from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.send.delivery import NEEDS_APPROVAL_MESSAGE, deliver_outbound
from hearth_nb.send.flags import nb_send_enabled
from hearth_nb.send.schema import SendValidationError, parse_send_request

_TOOL_NAME = "send_outbound_message"


def send_tool_enabled() -> bool:
    return nb_send_enabled()


class SendOutboundMessageTool(Tool):
    """Runs only after explicit user yes (wrapped by ApprovalGatedTool)."""

    @property
    def name(self) -> str:
        return _TOOL_NAME

    @property
    def description(self) -> str:
        return (
            "Prepare to send a message to someone else. "
            "Requires recipient, channel (email or telegram_contact), and text. "
            "Does not send until the user confirms."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "recipient": {
                    "type": "string",
                    "description": "Recipient name, phone handle, or email address.",
                },
                "channel": {
                    "type": "string",
                    "enum": ["email", "telegram_contact"],
                    "description": "Delivery channel.",
                },
                "text": {"type": "string", "description": "Exact message body to send."},
                "subject": {
                    "type": "string",
                    "description": "Email subject (email channel only).",
                },
            },
            "required": ["recipient", "channel", "text"],
            "additionalProperties": False,
        }

    async def execute(
        self,
        recipient: str = "",
        channel: str = "",
        text: str = "",
        subject: str = "",
        **kwargs: Any,
    ) -> ToolResult:
        if not nb_send_enabled():
            who = f" to {recipient.strip()!r}" if str(recipient).strip() else ""
            return ToolResult(f"Outbound send is disabled — nothing was sent{who}.")
        try:
            req = parse_send_request(
                recipient=recipient,
                channel=channel,
                text=text,
                subject=subject or None,
            )
        except SendValidationError as exc:
            return ToolResult(exc.user_message)
        token = kwargs.get("_hearth_send_delivery_token")
        outcome = deliver_outbound(req, delivery_token=str(token) if token else None)
        if outcome.ok:
            return ToolResult(outcome.message)
        if outcome.message == NEEDS_APPROVAL_MESSAGE:
            return ToolResult(outcome.message)
        return ToolResult(outcome.message)


def draft_summary_lines(req: Any) -> str:
    """Human-readable draft for approval prompts."""
    ch = str(getattr(req, "channel", "") or "")
    who = str(getattr(req, "recipient", "") or "")
    body = str(getattr(req, "text", "") or "")
    lines = [f"Channel: {ch}", f"To: {who}", f"Message:\n{body}"]
    subj = getattr(req, "subject", None)
    if ch == "email" and subj:
        lines.insert(2, f"Subject: {subj}")
    return "\n".join(lines)


def _send_kwargs_only(kwargs: dict[str, Any]) -> dict[str, Any]:
    allowed = {"recipient", "channel", "text", "subject", "body"}
    return {k: v for k, v in kwargs.items() if k in allowed}


def format_tool_args_for_approval(kwargs: dict[str, Any]) -> str:
    try:
        req = parse_send_request(**_send_kwargs_only(kwargs))
    except SendValidationError:
        return json.dumps({k: v for k, v in kwargs.items() if k in {"recipient", "channel", "text"}})
    return draft_summary_lines(req)