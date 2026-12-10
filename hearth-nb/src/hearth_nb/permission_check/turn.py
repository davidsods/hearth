"""Telegram phrase + fixed-path reply."""

from __future__ import annotations

import re

from hearth_nb.permission_check.flags import nb_permission_check_enabled
from hearth_nb.permission_check.probe import format_permission_report, probe_permissions

_CHECK = re.compile(r"^\s*check\s+permissions\s*\.?\s*$", re.I)


def user_message_requests_permission_check(text: str) -> bool:
    return bool(_CHECK.match(text.strip()))


def permission_check_turn_reply(user_text: str) -> str | None:
    if not nb_permission_check_enabled() or not user_message_requests_permission_check(user_text):
        return None
    return format_permission_report(probe_permissions())


def handle_permission_check_turn(user_text: str, **_: object) -> str | None:
    return permission_check_turn_reply(user_text)