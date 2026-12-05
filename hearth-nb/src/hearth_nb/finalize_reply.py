"""Sanitize, redact secrets, and verify action claims before a reply leaves the runner."""

from __future__ import annotations

from typing import Any, Sequence

from hearth_nb.action_verify import (
    ToolResultRecord,
    honest_executor_reply,
    verify_claimed_actions,
)
from hearth_nb.reply_sanitize import sanitize_assistant_reply
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.stub_capability_reply import finalize_stub_capability_turn_reply


def finalize_turn_reply(
    user_text: str,
    reply: str,
    *,
    tool_results: Sequence[ToolResultRecord],
    memory: Any | None = None,
    pattern_saved: tuple[str, str] | None = None,
) -> str:
    text = finalize_stub_capability_turn_reply(user_text, reply or "")
    text = sanitize_assistant_reply(text)
    text = redact_secrets(text)
    text = honest_executor_reply(text)
    text = verify_claimed_actions(
        user_text,
        text,
        tool_results=tool_results,
        memory=memory,
        pattern_saved=pattern_saved,
    )
    return redact_secrets(text)