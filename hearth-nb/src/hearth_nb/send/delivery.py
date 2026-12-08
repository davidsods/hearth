"""Run one approved outbound send with allow-list and idempotency."""

from __future__ import annotations

import hashlib

from hearth_nb.send.backend import SendDeliveryResult, resolve_send_backend
from hearth_nb.send.flags import send_allowed_recipients
from hearth_nb.send.schema import SendRequest


def idempotency_key_for(req: SendRequest) -> str:
    raw = f"{req.channel}\0{req.recipient.lower()}\0{req.text}\0{req.subject or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def recipient_allowed(recipient: str) -> bool:
    allow = send_allowed_recipients()
    if allow is None:
        return True
    return recipient.strip().lower() in allow


def deliver_outbound(req: SendRequest) -> SendDeliveryResult:
    if not recipient_allowed(req.recipient):
        return SendDeliveryResult(
            ok=False,
            message=(
                "That recipient is not on the send allow-list for this Mac, "
                "so I did not send anything."
            ),
        )
    key = idempotency_key_for(req)
    backend = resolve_send_backend()
    return backend.send(req, idempotency_key=key)