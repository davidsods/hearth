"""HEA-53: approval-gated outbound send with real (or recording) delivery."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.send.delivery import NEEDS_APPROVAL_MESSAGE, deliver_outbound
from hearth_nb.send.flags import nb_send_enabled
from hearth_nb.send.schema import SendRequest, SendValidationError, parse_send_request

_TOOL_NAME = "send_outbound_message"
_ATOM = r"[A-Z0-9!#$%&'*+/=?^_`{|}~-]+"
_LABEL = r"[A-Z0-9](?:[A-Z0-9-]*[A-Z0-9])?"
_ADDRESS = re.compile(rf"{_ATOM}(?:\.{_ATOM})*@(?:{_LABEL}\.)+{_LABEL}", re.ASCII | re.I)


def send_tool_enabled() -> bool:
    return nb_send_enabled()


def read_draft_for_send(draft_id: str) -> tuple[SendRequest, dict[str, str]] | None:
    from hearth_nb.documents.sanitize import sanitize_document_text
    from hearth_nb.mail.drafts import read_draft
    from hearth_nb.secret_redaction import redact_credentials

    snapshot = read_draft(draft_id)
    addresses, subject, body = (snapshot.get(key) for key in ("to", "subject", "body"))
    if (snapshot.get("cc") != [] or snapshot.get("bcc") != []
            or not isinstance(addresses, list) or len(addresses) != 1):
        return None
    recipient = addresses[0]
    if not isinstance(recipient, str) or not _ADDRESS.fullmatch(recipient):
        return None
    if not isinstance(subject, str) or len(subject.splitlines()) != 1 or not isinstance(body, str):
        return None
    text = "\n".join(body.splitlines()).strip()
    if any(sanitize_document_text(value) != value or redact_credentials(value) != value
           for value in (recipient, subject, text)):
        return None
    try:
        req = parse_send_request(recipient=recipient, channel="email", text=text, subject=subject)
    except SendValidationError:
        return None
    digest = hashlib.sha256(json.dumps([recipient, subject, body]).encode()).hexdigest()
    return req, {"draft_id": draft_id, "revision": digest}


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
        contact_name = kwargs.get("contact_draft_name")
        if not contact_name and not nb_send_enabled():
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
        if req.channel == "imessage" and not contact_name:
            return ToolResult("Messages delivery requires a Contacts draft.")
        if contact_name:
            from hearth_nb.egress_policy import to_thread_with_context
            from hearth_nb.send.contact_draft import copyable_draft, safe_draft_text, send_unavailability

            if not all(safe_draft_text(value) for value in (req.text, req.subject or "", req.recipient)):
                return ToolResult("The draft contains credentials or control characters. I did not send it.")
            reason = await to_thread_with_context(send_unavailability, req)
            if reason:
                return ToolResult(copyable_draft(req, contact_name, reason))
        if "mail_draft" in kwargs:
            from hearth_nb.egress_policy import to_thread_with_context

            binding = kwargs["mail_draft"]
            current = None
            draft_id = binding.get("draft_id") if isinstance(binding, dict) else None
            if isinstance(draft_id, str) and draft_id:
                current = await to_thread_with_context(read_draft_for_send, draft_id)
            if current != (req, binding):
                return ToolResult("The Mail draft changed or is unavailable. I did not send anything.")
        token = kwargs.get("_hearth_send_delivery_token")
        outcome = deliver_outbound(
            req, delivery_token=str(token) if token else None, contact_draft=bool(contact_name),
        )
        if contact_name:
            if not outcome.ok:
                return ToolResult(copyable_draft(req, contact_name, outcome.message))
            if outcome.recorded:
                return ToolResult("Recorded in test mode. No real message was sent.")
        if outcome.ok:
            return ToolResult(outcome.message)
        if outcome.message == NEEDS_APPROVAL_MESSAGE:
            return ToolResult(outcome.message)
        return ToolResult(outcome.message)


def draft_summary_lines(req: Any, *, contact_name: str = "") -> str:
    """Human-readable draft for approval prompts."""
    ch = str(getattr(req, "channel", "") or "")
    who = str(getattr(req, "recipient", "") or "")
    body = str(getattr(req, "text", "") or "")
    if contact_name:
        who = f"{contact_name} <{who}>"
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
    return draft_summary_lines(req, contact_name=kwargs.get("contact_draft_name") or "")
