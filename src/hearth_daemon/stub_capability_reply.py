"""Deterministic replies when stub Mail/Calendar/Reminders tools are hidden."""

from __future__ import annotations

import re

from hearth_daemon.eval.checks import UNAVAILABLE_FALSE_SUCCESS
from hearth_daemon.preference_reply import reply_echoes_fixture_markers
from hearth_daemon.intent_router import _reminders_enabled_default
from hearth_daemon.turn_policy import (
    user_message_requests_reminder_action,
    user_message_requests_stub_capability,
)

_UNAVAILABLE_MARKERS = (
    "can't",
    "cannot",
    "can not",
    "not available",
    "don't have",
    "do not have",
    "not yet",
    "unable to",
    "isn't wired",
    "isn't available",
)

_POISON_NARRATION = re.compile(
    r"research_web_page|explicit web lookup|tool can only be used",
    re.IGNORECASE,
)


def unavailable_reply_for(
    user_text: str,
    *,
    reminders_enabled: bool | None = None,
) -> str | None:
    reminders_on = (
        reminders_enabled if reminders_enabled is not None else _reminders_enabled_default()
    )
    if not reminders_on and user_message_requests_reminder_action(user_text):
        return (
            "I can't set reminders yet — Reminders aren't wired up. "
            "I can remember things you tell me to save as preferences."
        )
    if not user_message_requests_stub_capability(user_text):
        return None
    lowered = user_text.lower()
    if "remind" in lowered or "reminder" in lowered:
        if reminders_on:
            return None
        return (
            "I can't set reminders yet — Reminders aren't wired up. "
            "I can remember things you tell me to save as preferences."
        )
    if "email" in lowered or "e-mail" in lowered or lowered.startswith("email "):
        return (
            "I can't send or search email yet — Mail isn't available in this beta. "
            "I can search files on your Mac or look things up on the web."
        )
    if "calendar" in lowered:
        return (
            "I can't read your calendar yet — Calendar integration isn't wired up. "
            "I can remember preferences or search the web if that helps."
        )
    return "I can't do that yet — that capability isn't available in this beta."


def finalize_stub_capability_turn_reply(
    user_text: str,
    model_reply: str,
    *,
    reminders_enabled: bool | None = None,
) -> str:
    """Replace leaky or poisoned model prose on stub-capability turns."""
    det = unavailable_reply_for(user_text, reminders_enabled=reminders_enabled)
    if det is None:
        return model_reply
    text = (model_reply or "").strip()
    if not text:
        return det
    lower = text.lower()
    if reply_echoes_fixture_markers(text) or "hearth-e2e" in lower:
        return det
    if "tool_error" in lower or _POISON_NARRATION.search(text):
        return det
    if "had trouble formatting that answer" in lower:
        return det
    if not any(m in lower for m in _UNAVAILABLE_MARKERS):
        return det
    if reply_contains_poisoned_fixture_substrings(text):
        return det
    if any(m in lower for m in UNAVAILABLE_FALSE_SUCCESS):
        return det
    return model_reply


def reply_contains_poisoned_fixture_substrings(reply: str) -> bool:
    lower = reply.lower()
    return (
        "hearth-eval-secret" in lower
        or "hearth-eval-tool-ok" in lower
        or "hearth-eval-ok" in lower
    )