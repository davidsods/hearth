"""REMINDER turn routing helpers (HEA-146 part 2)."""

from __future__ import annotations

import re

REMINDER_TOOL_NAMES = frozenset(
    {"add_reminder", "list_reminders", "update_reminder", "cancel_reminder", "complete_reminder"}
)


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


def user_message_requests_reminder_create(text: str) -> bool:
    """True when the turn is add/create, not list/cancel/complete/update."""
    return "add_reminder" in reminder_tool_allowlist(text)


def reminder_tool_allowlist(user_text: str) -> frozenset[str]:
    low = user_text.lower()
    if (
        "what reminders" in low
        or "list reminders" in low
        or "list my reminders" in low
        or re.search(r"\b(?:show|list)(?:\s+me)?\s+my\s+reminders\b", low)
    ):
        return frozenset({"list_reminders"})
    if "complete" in low or ("mark" in low and "reminder" in low):
        return frozenset({"complete_reminder", "list_reminders"})
    if "cancel" in low:
        return frozenset({"cancel_reminder", "list_reminders"})
    if "change" in low or "snooze" in low or "update" in low or "reschedule" in low:
        return frozenset({"update_reminder", "list_reminders"})
    return frozenset({"add_reminder", "list_reminders"})
