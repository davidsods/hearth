"""REMINDER turn routing helpers (HEA-146 part 2)."""

from __future__ import annotations

import re

REMINDER_TOOL_NAMES = frozenset(
    {"add_reminder", "list_reminders", "update_reminder", "cancel_reminder", "complete_reminder"}
)

_NAMED_CANCELLATION = re.compile(
    r"(?:please +)?cancel +(?:the|my) +"
    r"(?:reminder +(?:to|about|for) +(?P<after>[^\n]+)|(?P<before>[^\n]+?) +reminder)",
    re.IGNORECASE,
)


def named_reminder_cancel_target(text: str) -> str | None:
    """Extract the title reference from a standalone cancellation command."""
    match = _NAMED_CANCELLATION.fullmatch(text.strip().rstrip(".!?"))
    if match is None:
        return None
    target = (match["before"] or match["after"]).strip().casefold()
    return target.removeprefix("the ").strip() or None


def user_message_requests_reminder_action(text: str) -> bool:
    low = text.lower()
    return (
        "remind me" in low
        or (
            "reminder" in low
            and any(
                w in low
                for w in ("cancel", "complete", "list", "what", "change", "update", "edit", "reschedule")
            )
        )
        or "what reminders do i have" in low
    )


def reminder_tool_allowlist(user_text: str) -> frozenset[str]:
    low = user_text.lower()
    if "what reminders" in low or "list reminders" in low:
        return frozenset({"list_reminders"})
    if "complete" in low or ("mark" in low and "reminder" in low):
        return frozenset({"complete_reminder", "list_reminders"})
    if "cancel" in low:
        return frozenset({"cancel_reminder", "list_reminders"})
    if "change" in low or "snooze" in low or "update" in low or "reschedule" in low:
        return frozenset({"update_reminder", "list_reminders"})
    return frozenset({"add_reminder", "list_reminders"})
