"""HEA-444: draft a message to one Contacts recipient for HEA-53 approval."""

from __future__ import annotations

import os
import re
from dataclasses import asdict
from typing import TYPE_CHECKING

from hearth_nb.approvals import ApprovalGate, ImpactTag
from hearth_nb.contacts.runtime import find_contacts, format_contact_lookup_reply, nb_contacts_enabled
from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.secret_redaction import redact_credentials
from hearth_nb.send.delivery import recipient_allowed
from hearth_nb.send.flags import HEARTH_NB_SEND_BACKEND_ENV, nb_send_enabled, send_backend_name
from hearth_nb.send.schema import SendRequest, SendValidationError, parse_send_request

if TYPE_CHECKING:
    from hearth_nb.turn.context import TurnContext

FLAG = "HEARTH_NB_CONTACT_MESSAGE_DRAFT_ENABLED"
ACTION = "send_outbound_message"
_QUOTED_LOCAL_PART = re.compile(r'"(?:[\x20-\x21\x23-\x5b\x5d-\x7e]|\\[\x20-\x7e])+"')
_QUOTED_STRING = r'"(?:[^"\\]|\\.)*"'
_BALANCED_QUOTED_NAME = re.compile(rf'(?:{_QUOTED_STRING}|\\[^"]|[^"\\])*\\?', re.S)
_ADDRESS_TAIL = re.compile(r"[^\s@]*\s*@")
_DRAFT_STYLE = r"that|saying|about"
_ADDRESS_TAIL_BEFORE_DRAFT = re.compile(
    rf"[^@:\r\n]*@[^\s:]*(?:\s+(?:{_DRAFT_STYLE})\s+|\s*:)", re.I,
)
# A malformed address can contain a colon before its @. An unclosed quote also
# needs to stop at a draft keyword so an @ in the body stays part of the body.
_QUOTED_ADDRESS_PREFIX = (
    rf'(?:my\s+)?[^"\s@:]*(?>{_QUOTED_STRING}(?:{_QUOTED_STRING}|[^\s@"])*|"(?:(?!\s(?:{_DRAFT_STYLE})\s)[^"@])*)@'
)
_CONTACT_MESSAGE = re.compile(
    r"(?:please\s+)?(?:draft\s+(?:an?\s+)?)?(?P<verb>text|email)\s+(?:to\s+)?"
    # Keep the address prefix and balanced quotes intact when matching the delimiter.
    rf"(?P<name>(?>{_QUOTED_ADDRESS_PREFIX}|{_QUOTED_STRING}|.)(?:(?>{_QUOTED_STRING}|.))*?)"
    rf"(?P<delimiter>\s+(?P<style>{_DRAFT_STYLE})\s+|:\s*)(?P<body>.+)", re.I | re.S,
)
_GROUP = re.compile(r"[,;&]|\band\b|\b(?:everyone|group chat)\b", re.I)
_PHONE = re.compile(r"\+?[0-9 ().-]+", re.ASCII)
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def enabled() -> bool:
    return os.getenv(FLAG, "").strip().lower() in {"1", "true", "yes", "on"}


def contains_contact_draft_request(text: str) -> bool:
    return enabled() and _CONTACT_MESSAGE.fullmatch(text.strip()) is not None


def safe_draft_text(text: str) -> bool:
    return not _CONTROL.search(text) and redact_credentials(text) == text


def _quoted_address_continues_after_colon(recipient: str, delimiter: str, body: str) -> bool:
    # A separate name suffix such as Miller makes the colon a draft separator.
    suffix = recipient.rpartition('"')[2]
    if suffix[:1].isspace() and any(char.isalnum() for char in suffix):
        return False
    # A second separator just after the address tail also exposes a colon split
    # through a malformed address whose local part contains spaces.
    return bool(
        (delimiter == ":" and _ADDRESS_TAIL.match(body)) or _ADDRESS_TAIL_BEFORE_DRAFT.match(body)
    )


def send_unavailability(req: SendRequest) -> str | None:
    if not enabled() or not nb_send_enabled():
        return "Sending is disabled."
    if not recipient_allowed(req.recipient):
        return "This recipient is outside the send allow-list."
    from hearth_nb.mail.fixture import mail_fixture_active
    from hearth_nb.permission_check.probe import _automation

    if send_backend_name() == "recording" and os.environ.get(HEARTH_NB_SEND_BACKEND_ENV):
        return None
    if mail_fixture_active() or send_backend_name() not in {"mail", "mail_app", "mail.app"}:
        return "Delivery is unavailable."
    bundle = "com.apple.mail" if req.channel == "email" else "com.apple.iChat"
    if _automation(bundle) != "granted":
        return "Mail access is unavailable." if req.channel == "email" else "Messages access is unavailable."
    return None


def copyable_draft(req: SendRequest, contact_name: str, reason: str) -> str:
    from hearth_nb.tools.outbound_send import draft_summary_lines

    return f"{reason}\n\nYou can copy this draft:\n{draft_summary_lines(req, contact_name=contact_name)}"


async def request_contact_send(
    req: SendRequest, contact_name: str, gate: ApprovalGate | None, chat_id: str, user_id: str,
) -> str:
    reason = await to_thread_with_context(send_unavailability, req)
    if not reason and (gate is None or not user_id or gate._executor_for(ACTION) is None):
        reason = "Send approval is unavailable."
    if reason:
        return copyable_draft(req, contact_name, reason)
    assert gate is not None
    prompt = gate.request(
        chat_id, action_type=ACTION, impact=ImpactTag.OUTBOUND, summary="Send contact draft",
        payload={**asdict(req), "contact_draft_name": contact_name}, user_id=user_id,
    )
    if prompt.startswith(("I need your approval", "The previous approval")):
        return f"{prompt}\n\nTo revise the message, reply Edit: followed by the new text."
    return copyable_draft(req, contact_name, prompt)


async def draft_contact_message(ctx: TurnContext) -> str | None:
    if not enabled():
        return None
    match = _CONTACT_MESSAGE.fullmatch(ctx.user_text.strip())
    if match is None:
        return None
    from hearth_nb.tools.outbound_send import _ADDRESS

    recipient_text = match["name"]
    channel = "imessage" if match["verb"].lower() == "text" else "email"
    query = " ".join(recipient_text.split())
    if channel == "email" and _ADDRESS.fullmatch(query):
        return None
    quoted_address = channel == "email" and '"' in recipient_text and "@" in recipient_text
    body = match["body"].strip()
    if not quoted_address:
        if query.casefold().startswith("my "):
            query = query[3:]
        if channel == "email" and '"' in recipient_text and "@" in body:
            colon_in_address = (
                match["style"] is None
                and _quoted_address_continues_after_colon(recipient_text, match["delimiter"], body)
            )
            unquoted_name = re.sub(_QUOTED_STRING, "", recipient_text, flags=re.S)
            open_angle = unquoted_name.rfind("<") > unquoted_name.rfind(">")
            if colon_in_address or open_angle or not _BALANCED_QUOTED_NAME.fullmatch(recipient_text):
                return (
                    "That email address is unusable. Please repeat the request with a valid address "
                    "and use 'that' before the draft text."
                )
        if _GROUP.search(query):
            return "I can draft a message to one person at a time. Who should receive it?"
    field = "phone" if channel == "imessage" else "email"
    if not safe_draft_text(body):
        return "Please remove any credentials or control characters from the draft."
    subject = None
    if (match["style"] or "").lower() == "about":
        topic = " ".join(body.split()).rstrip(".") or body
        if channel == "email":
            subject = topic[:1].upper() + topic[1:]
        if "?" not in body and "!" not in body:
            body = f"I wanted to reach out about {topic}. Could we discuss it when you have a chance?"
        if not safe_draft_text(body) or (subject and not safe_draft_text(subject)):
            return "Please remove any credentials or control characters from the draft."
    if quoted_address:
        local_part, _, domain = recipient_text.rpartition("@")
        if (
            not _QUOTED_LOCAL_PART.fullmatch(local_part)
            or not _ADDRESS.fullmatch(f"user@{domain}")
            or not safe_draft_text(recipient_text)
        ):
            return f"That email address is unusable. You can copy this draft:\n{body}"
        try:
            req = parse_send_request(recipient=recipient_text, channel=channel, text=body, subject=subject)
        except SendValidationError as exc:
            return exc.user_message
        return await request_contact_send(req, "Typed address", ctx.approval_gate, ctx.chat_id, ctx.user_id or "")
    if not nb_contacts_enabled():
        return f"Contacts lookup is disabled. You can copy this draft:\n{body}"
    result = await to_thread_with_context(find_contacts, query)
    if result.permission != "granted" or len(result.matches) != 1:
        reply = redact_credentials(format_contact_lookup_reply(result, (field,)))
        if len(result.matches) > 1:
            return f"{reply}\nPlease repeat the request with the person's full name."
        return f"{reply}\n\nYou can copy this draft:\n{body}"
    contact = result.matches[0]
    contact_name = " ".join(contact.display_name.split())
    if not contact_name or not safe_draft_text(contact_name):
        contact_name = "Contact"
    options = contact.phones if channel == "imessage" else contact.emails
    addresses = {address.strip() for address in options if address.strip()}
    if len(addresses) != 1:
        detail = "has multiple options" if addresses else "is missing"
        return f"The {field} for {contact_name} {detail} in Contacts. You can copy this draft:\n{body}"
    recipient = addresses.pop()
    if channel == "email":
        valid = _ADDRESS.fullmatch(recipient)
    else:
        valid = _PHONE.fullmatch(recipient) and 7 <= len(re.sub(r"\D", "", recipient)) <= 15
    if not valid or not safe_draft_text(recipient):
        return f"The {field} for {contact_name} is unusable. You can copy this draft:\n{body}"
    try:
        req = parse_send_request(recipient=recipient, channel=channel, text=body, subject=subject)
    except SendValidationError as exc:
        return exc.user_message
    return await request_contact_send(req, contact_name, ctx.approval_gate, ctx.chat_id, ctx.user_id or "")
