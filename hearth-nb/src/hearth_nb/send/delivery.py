"""Run one approved outbound send with allow-list and idempotency."""

from __future__ import annotations

from hearth_nb.send.backend import (
    RECORDING_DUPLICATE_MESSAGE,
    RecordingSendBackend,
    SendDeliveryResult,
    resolve_send_backend,
)
from hearth_nb.send.delivery_approval import consume_send_delivery_token, payload_hash_for_request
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


def idempotency_key_for(req: SendRequest, *, contact_draft: bool = False) -> str:
    # Legacy keys lack delivery provenance. Contacts uses its own exact-payload digest.
    return payload_hash_for_request(req, contact_draft=contact_draft)


def recipient_allowed(recipient: str) -> bool:
    allow = send_allowed_recipients()
    if allow is None:
        return True
    return recipient.strip().lower() in allow


def deliver_outbound(
    req: SendRequest,
    *,
    delivery_token: str | None = None,
    contact_draft: bool = False,
) -> SendDeliveryResult:
    if not consume_send_delivery_token(delivery_token, req, contact_draft=contact_draft):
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
    backend = resolve_send_backend()
    recording = isinstance(backend, RecordingSendBackend)
    key = idempotency_key_for(req, contact_draft=contact_draft)
    if recording:
        key = f"recording:{key}"
    begin = begin_send_idempotency(key)
    if begin == SendIdempotencyBegin.DUPLICATE:
        if recording:
            return SendDeliveryResult(ok=True, message=RECORDING_DUPLICATE_MESSAGE, recorded=True)
        return SendDeliveryResult(ok=True, message="Already sent (duplicate request ignored).")
    if begin == SendIdempotencyBegin.IN_FLIGHT:
        return SendDeliveryResult(ok=False, message=_IN_FLIGHT_MESSAGE)
    outcome = backend.send(req, idempotency_key=key)
    if outcome.recorded and not recording:
        release_send_idempotency(key)
    elif outcome.ok:
        confirm_send_idempotency(key)
    elif outcome.definitive_failure:
        release_send_idempotency(key)
    return outcome
