"""HEA-162: deterministic user lines from approval outcomes (flag-gated).

When ``HEARTH_NB_DENIED_REPLY_ENABLED`` is on, replace ambiguous negatives like
\"I didn't send that\" with explicit denial, pending, or post-approval failure text.
Flag off leaves every code path byte-identical to main.
"""

from __future__ import annotations

import os
import re
from typing import Sequence

from hearth_nb.action_verify import (
    ToolResultRecord,
    _SEND_TOOLS,
    _REMINDER_SET_TOOLS,
    _send_tool_records,
    msg_send_approval_pending,
)

HEARTH_NB_DENIED_REPLY_ENABLED_ENV = "HEARTH_NB_DENIED_REPLY_ENABLED"

MSG_DENIED_SEND = "OK, I didn't send it since you said no."
MSG_DENIED_REMINDER = "OK, I didn't set that reminder since you said no."
MSG_DENIED_GENERIC = "OK, I didn't do that since you said no."
MSG_SEND_FAILED_AFTER_APPROVAL = (
    "I tried to send it after you approved, but sending failed — nothing was sent."
)

_EXPLICIT_DENIAL = (
    "since you said no",
    "you said no",
    "approval was denied",
    "you denied",
    "denied approval",
    "did **not** run",
)
_EXPLICIT_PENDING = (
    "need your approval",
    "waiting for your approval",
    "reply **yes**",
    "approval before i",
)
_EXPLICIT_FAILURE = (
    "after you approved",
    "sending failed",
    "failed to send",
    "but it failed",
    "couldn't send",
    "could not send",
)

_VAGUE_NEGATIVE = re.compile(
    r"\b(?:didn'?t|did not|wasn'?t|was not)\s+(?:send|run|do|set|complete)",
    re.IGNORECASE,
)


def denied_reply_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_DENIED_REPLY_ENABLED_ENV)


def approval_denied_reply_for_action(action_type: str) -> str:
    if action_type in _SEND_TOOLS:
        return MSG_DENIED_SEND
    if action_type in _REMINDER_SET_TOOLS:
        return MSG_DENIED_REMINDER
    return MSG_DENIED_GENERIC


def _reply_already_names_denial(reply: str) -> bool:
    low = (reply or "").lower()
    return any(marker in low for marker in _EXPLICIT_DENIAL)


def _reply_already_names_pending(reply: str) -> bool:
    low = (reply or "").lower()
    return any(marker in low for marker in _EXPLICIT_PENDING)


def _reply_already_names_failure(reply: str) -> bool:
    low = (reply or "").lower()
    return any(marker in low for marker in _EXPLICIT_FAILURE)


def _is_vague_negative(reply: str) -> bool:
    text = (reply or "").strip()
    if not text or not _VAGUE_NEGATIVE.search(text):
        return False
    if (
        _reply_already_names_denial(text)
        or _reply_already_names_pending(text)
        or _reply_already_names_failure(text)
    ):
        return False
    return True


def send_failure_reply_flag_on(records: Sequence[ToolResultRecord]) -> tuple[str, str] | None:
    """Outcomes for send tools when the HEA-162 flag is on. None if send succeeded."""
    send_recs = _send_tool_records(records)
    if not send_recs:
        return None
    if any(rec.status == "ok" for rec in send_recs):
        return None
    denied = [
        rec
        for rec in send_recs
        if rec.cause == "denied" or str(rec.outcome).lower() == "denied"
    ]
    if denied:
        return MSG_DENIED_SEND, "approval_denied"
    from hearth_nb.approval_provenance import is_genuine_approval_record

    pending = [rec for rec in send_recs if is_genuine_approval_record(rec)]
    if pending:
        rec = pending[-1]
        return msg_send_approval_pending(rec.name, rec.content), "approval_pending"
    failed = [rec for rec in send_recs if rec.status == "error"]
    if failed:
        return MSG_SEND_FAILED_AFTER_APPROVAL, "send_failed_after_approval"
    from hearth_nb.action_verify import MSG_SEND

    return MSG_SEND, "no_successful_send"


def finalize_approval_outcome_reply_if_enabled(
    reply: str,
    tool_results: Sequence[ToolResultRecord],
) -> str:
    """Rewrite vague negatives using the latest approval-gated tool outcome."""
    if not denied_reply_enabled():
        return reply
    if not _is_vague_negative(reply):
        return reply
    picked = send_failure_reply_flag_on(tool_results)
    if picked is not None:
        return picked[0]
    from hearth_nb.approval_provenance import is_genuine_approval_record

    for rec in reversed(list(tool_results)):
        if rec.cause == "denied" or str(rec.outcome).lower() == "denied":
            return approval_denied_reply_for_action(rec.name)
        # HEA-382: a read-only result that merely mentions approval_required
        # is not a pending approval and must not be relayed as one.
        if is_genuine_approval_record(rec):
            return msg_send_approval_pending(rec.name, rec.content)
    return reply
