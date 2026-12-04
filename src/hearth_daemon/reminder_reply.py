"""Ensure reminder tool results surface in the user-visible reply."""

from __future__ import annotations


def finalize_reminder_turn_reply(
    user_text: str,
    reply: str,
    *,
    tools_invoked: list[str],
    tool_receipts: list[str],
) -> str:
    from hearth_daemon.turn_policy import user_message_requests_reminder_action

    if not user_message_requests_reminder_action(user_text):
        return reply
    if not any(t in tools_invoked for t in ("add_reminder", "update_reminder", "cancel_reminder", "complete_reminder", "list_reminders")):
        return reply
    text = (reply or "").strip()
    lower = text.lower()
    if "reminder set" in lower or "reminder already set" in lower or "canceled reminder" in lower:
        return reply
    if "date and time" in lower and "reminder" in lower:
        return reply
    if tool_receipts:
        primary = tool_receipts[-1].strip()
        if primary and not primary.startswith("TOOL_ERROR"):
            if not text or text.lower() in ("done.", "done", "ok", "okay"):
                return primary
    return reply