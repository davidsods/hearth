"""Run one approved outbound send with allow-list and idempotency."""

from __future__ import annotations

import hashlib

from hearth_nb.send.backend import SendDeliveryResult, resolve_send_backend
from hearth_nb.send.delivery_approval import consume_send_delivery_token
from hearth_nb.send.flags import send_allowed_recipients
from hearth_nb.send.schema import SendRequest
from hearth_nb.send.sent_keys import (
    SendIdempotencyBegin,
    begin_send_idempotency,
    confirm_send_idempotency,
    release_send_idempotency,
)

NEEDS_APPROVAL_MESSAGE = (
    "This outbound send needs your approval before I can deliver it — nothing was sent."
)

_IN_FLIGHT_MESSAGE = (
    "That outbound send is already in progress or may have been sent — "
    "I did not send a duplicate."
)


def idempotency_key_for(req: SendRequest) -> str:
    raw = f"{req.channel}\0{req.recipient.lower()}\0{req.text}\0{req.subject or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def recipient_allowed(recipient: str) -> bool:
    allow = send_allowed_recipients()
    if allow is None:
        return True
    return recipient.strip().lower() in allow


def deliver_outbound(
    req: SendRequest,
    *,
    delivery_token: str | None = None,
) -> SendDeliveryResult:
    if not consume_send_delivery_token(delivery_token, req):
        return SendDeliveryResult(ok=False, message=NEEDS_APPROVAL_MESSAGE)
    if not recipient_allowed(req.recipient):
        return SendDeliveryResult(
            ok=False,
            message=(
                "That recipient is not on the send allow-list for this Mac, "
                "so I did not send anything."
            ),
            definitive_failure=True,
        )
    key = idempotency_key_for(req)
    begin = begin_send_idempotency(key)
    if begin == SendIdempotencyBegin.DUPLICATE:
        return SendDeliveryResult(ok=True, message="Already sent (duplicate request ignored).")
    if begin == SendIdempotencyBegin.IN_FLIGHT:
        return SendDeliveryResult(ok=False, message=_IN_FLIGHT_MESSAGE)
    backend = resolve_send_backend()
    outcome = backend.send(req, idempotency_key=key)
    if outcome.ok:
        confirm_send_idempotency(key)
        return outcome
    if outcome.definitive_failure:
        release_send_idempotency(key)
    return outcome