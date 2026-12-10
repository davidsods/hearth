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


_REMIND_ME_CREATE = re.compile(r"^\s*(?:please\s+)?remind\s+me\b", re.IGNORECASE)
_ADD_REMINDER_CREATE = re.compile(
    r"^\s*(?:please\s+)?add\s+(?:a\s+)?reminder\b",
    re.IGNORECASE,
)
_REMIND_ME_RECALL = re.compile(
    r"^\s*remind\s+me\s+(?:what|when|where|who|how|if)\b",
    re.IGNORECASE,
)
_LIFECYCLE_COMPLETE = re.compile(
    r"^\s*(?:please\s+)?(?:complete|mark(?:\s+as)?\s+complete)\b",
    re.IGNORECASE,
)
_LIFECYCLE_UPDATE = re.compile(
    r"^\s*(?:please\s+)?(?:update|change|snooze|reschedule|edit)\b",
    re.IGNORECASE,
)


def user_message_explicit_reminder_create(text: str) -> bool:
    """Add/create phrasing (remind me… / add a reminder…), not lifecycle on an existing row."""
    t = text or ""
    if _REMIND_ME_RECALL.match(t.strip()):
        return False
    if _REMIND_ME_CREATE.match(t):
        return True
    return _ADD_REMINDER_CREATE.match(t) is not None


def user_message_requests_reminder_lifecycle_command(text: str) -> bool:
    """True when the user commands list/cancel/complete/update on an existing reminder."""
    t = text or ""
    low = t.lower()
    if not user_message_requests_reminder_action(t):
        return False
    if user_message_explicit_reminder_create(t):
        return False
    if (
        "what reminders" in low
        or "list reminders" in low
        or "list my reminders" in low
        or re.search(r"\b(?:show|list)(?:\s+me)?\s+my\s+reminders\b", low)
    ):
        return True
    if re.match(r"^\s*(?:please\s+)?cancel\b", low) and (
        "reminder" in low or "remind" in low
    ):
        return True
    if "reminder" in low and (
        _LIFECYCLE_COMPLETE.match(t)
        or ("mark" in low and "complete" in low)
        or _LIFECYCLE_UPDATE.match(t)
    ):
        return True
    return False


def user_message_requests_reminder_create(text: str) -> bool:
    """True when the turn is add/create, not list/cancel/complete/update."""
    if not user_message_requests_reminder_action(text):
        return False
    return not user_message_requests_reminder_lifecycle_command(text)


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
