"""REMINDER turn routing helpers (HEA-146 part 2)."""

from __future__ import annotations

import re

from hearth_nb.reminders.when import as_remind_me

REMINDER_TOOL_NAMES = frozenset(
    {
        "add_reminder",
        "list_reminders",
        "update_reminder",
        "cancel_reminder",
        "complete_reminder",
        "snooze_reminder",
    }
)

_REMIND_ME_CREATE = re.compile(r"^\s*(?:please\s+)?remind\s+me\b", re.IGNORECASE)
_ADD_REMINDER_CREATE = re.compile(
    r"^\s*(?:please\s+)?add\s+(?:a\s+)?reminder\b",
    re.IGNORECASE,
)
_SET_REMINDER_CREATE = re.compile(
    r"^\s*(?:please\s+)?(?:create|set)\s+(?:a\s+)?reminder\b",
    re.IGNORECASE,
)
_REMIND_ME_RECALL = re.compile(
    r"^\s*remind\s+me\s+(?:what|when|where|who|how|if)\b",
    re.IGNORECASE,
)
# HEA-664: clearly about being reminded, in a form that the parser doesn't read. The tool is offered,
# so the model never says that reminders don't exist.
_LOOSE_CREATE = re.compile(
    r"(?<!\bto\s)\bremind\s+me\b(?!\s+(?:what|when|where|who|how|if|why|which|of|about)\b)"
    r"|\b(?:need|want)\s+reminding\b"
    r"|^\s*(?:please\s+)?(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?)?(?:set|add|create|make)\s+(?:[\w-]+\s+){0,2}reminders?\b",
    re.IGNORECASE,
)
# A question about reminders in general. The tool is offered so that the answer is true.
_ABOUT_REMINDERS = re.compile(
    r"^\s*(?:how\s+(?:do|can|would)\s+i\s+(?:set|add|create|make|get|use)\s+(?:up\s+)?(?:a\s+|my\s+)?reminders?\b"
    r"|how\s+do\s+(?:your\s+)?reminders\s+work|(?:do|can|could)\s+you\s+(?:have|do|support|offer|handle|give\s+me)\s+reminders\b"
    r"|(?:can|could)\s+you\s+(?:set|add|create|make)\s+(?:up\s+)?(?:a\s+)?reminders?\s*(?:for\s+me)?\s*[?.!]*\s*$)",
    re.IGNORECASE,
)
_NAMES_EXISTING = re.compile(
    r"\b(?:cancel|complete|delete|remove|change|update|edit|move|reschedule|snooze|mark|list|show)\b.*\breminders?\b",
    re.IGNORECASE | re.DOTALL,
)
_LIST_REMINDERS = re.compile(
    r"""
    \b(?:
        (?:show|list|display|view)(?:\s+me)?(?:\s+all)?(?:\s+my)?\s+reminders
        |what(?:'s|\s+are|\s+were)\s+(?:on\s+)?my\s+reminders
        |what\s+reminders(?:\s+do\s+i\s+have|\s+are\s+there|\s+have\s+i)?
        |do\s+i\s+have(?:\s+any)?\s+reminders
        |reminders\s+do\s+i\s+have
    )\b
    """,
    re.IGNORECASE | re.VERBOSE,
)
_LIFECYCLE_CANCEL = re.compile(
    r"^\s*(?:please\s+)?(?:cancel|delete|remove)(?:\s+my)?(?:\s+the)?\b",
    re.IGNORECASE,
)
_LIFECYCLE_COMPLETE = re.compile(
    r"^\s*(?:please\s+)?(?:complete|mark(?:\s+as)?\s+(?:done|complete)|check\s+off)\b",
    re.IGNORECASE,
)
_LIFECYCLE_UPDATE = re.compile(
    r"^\s*(?:please\s+)?(?:update|change|move|reschedule|snooze|edit|postpone|delay)\b",
    re.IGNORECASE,
)


def user_message_asks_about_reminders(text: str) -> bool:
    return _ABOUT_REMINDERS.match(text or "") is not None


def _loosely_asks_for_reminder(text: str) -> bool:
    text = text or ""
    return (_LOOSE_CREATE.search(text) or _ABOUT_REMINDERS.match(text)) is not None and _NAMES_EXISTING.search(text) is None


def user_message_explicit_reminder_create(text: str) -> bool:
    """Add/create phrasing (remind me… / add|set|create a reminder…)."""
    t = text or ""
    if _REMIND_ME_RECALL.match(t.strip()):
        return False
    if _REMIND_ME_CREATE.match(t):
        return True
    if _ADD_REMINDER_CREATE.match(t):
        return True
    return _SET_REMINDER_CREATE.match(t) is not None or as_remind_me(t) is not None


def user_message_list_reminders_command(text: str) -> bool:
    """User wants to see existing reminders (not create one)."""
    return _LIST_REMINDERS.search((text or "").strip()) is not None


def user_message_requests_reminder_action(text: str) -> bool:
    low = text.lower()
    if _REMIND_ME_CREATE.match(text or ""):
        return True
    if _ADD_REMINDER_CREATE.match(text or "") or _SET_REMINDER_CREATE.match(text or ""):
        return True
    if as_remind_me(text) is not None or user_message_list_reminders_command(text) or _loosely_asks_for_reminder(text):
        return True
    return (
        "reminder" in low
        and any(
            w in low
            for w in (
                "cancel",
                "complete",
                "list",
                "what",
                "change",
                "update",
                "edit",
                "reschedule",
                "delete",
                "remove",
                "move",
                "snooze",
                "mark",
            )
        )
    )


def user_message_requests_reminder_lifecycle_command(text: str) -> bool:
    """True when the user commands list/cancel/complete/update on an existing reminder."""
    t = text or ""
    low = t.lower()
    if not user_message_requests_reminder_action(t):
        return False
    if user_message_explicit_reminder_create(t):
        return False
    if user_message_list_reminders_command(t):
        return True
    if _LIFECYCLE_CANCEL.match(t) and ("reminder" in low or "remind" in low):
        return True
    if "reminder" in low and _LIFECYCLE_COMPLETE.match(t):
        return True
    if "reminder" in low and re.match(
        r"^\s*(?:please\s+)?mark\s+the\b", low
    ) and ("done" in low or "complete" in low):
        return True
    if "reminder" in low and _LIFECYCLE_UPDATE.match(t):
        return True
    return False


def user_message_requests_reminder_create(text: str) -> bool:
    """True when the turn is an explicit add/create, not lifecycle."""
    if not user_message_requests_reminder_action(text):
        return False
    if user_message_requests_reminder_lifecycle_command(text):
        return False
    return user_message_explicit_reminder_create(text)


def reminder_tool_allowlist(user_text: str) -> frozenset[str]:
    low = user_text.lower()
    if user_message_list_reminders_command(user_text) or (
        "what reminders" in low
        or "list reminders" in low
        or "list my reminders" in low
        or re.search(r"\b(?:show|list)(?:\s+me)?\s+my\s+reminders\b", low)
    ):
        return frozenset({"list_reminders"})
    if user_message_explicit_reminder_create(user_text):
        return frozenset({"add_reminder", "list_reminders"})
    if _loosely_asks_for_reminder(user_text):
        return frozenset({"add_reminder", "list_reminders"})
    if "complete" in low or ("mark" in low and "reminder" in low):
        return frozenset({"complete_reminder", "list_reminders"})
    if "cancel" in low or "delete" in low or "remove" in low:
        return frozenset({"cancel_reminder", "list_reminders"})
    if "snooze" in low:
        return frozenset({"snooze_reminder", "list_reminders"})
    if (
        "change" in low
        or "update" in low
        or "reschedule" in low
        or "move" in low
    ):
        return frozenset({"update_reminder", "list_reminders"})
    return frozenset({"add_reminder", "list_reminders"})