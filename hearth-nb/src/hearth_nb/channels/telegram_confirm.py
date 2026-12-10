"""Telegram inline approval buttons (HEA-103)."""

from __future__ import annotations

import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

_CALLBACK_BOUND = re.compile(r"^(yes|no|y|n):([0-9A-Za-z_-]+)$")
_BUTTON_YES_LABEL = "Do it"
_BUTTON_NO_LABEL = "Cancel"
CONFIRM_BUTTONS_FLAG = "HEARTH_NB_CONFIRM_BUTTONS_ENABLED"
LEGACY_CALLBACK_ANSWER = "This button expired, ask again."


def nb_confirm_buttons_enabled() -> bool:
    from hearth_nb.flags import is_flag_enabled

    return is_flag_enabled(CONFIRM_BUTTONS_FLAG)


def parse_approval_callback_data(data: str) -> tuple[bool, str] | None:
    """Return ``(approved, approval_id)`` when ``data`` is a bound approval callback."""
    match = _CALLBACK_BOUND.fullmatch(str(data or "").strip())
    if match is None:
        return None
    verb = match.group(1).lower()
    return (verb in {"y", "yes"}, match.group(2))


def callback_proves_confirm_delivery(buttons: list[list[str]] | None, approval_id: str) -> bool:
    """True when outbound buttons are bound to this pending approval id."""
    if not approval_id or not buttons:
        return False
    aid = str(approval_id)
    for row in buttons:
        for label in row:
            match = _CALLBACK_BOUND.fullmatch(str(label).strip())
            if match is not None and match.group(2) == aid:
                return True
    return False


def approval_button_rows(approval_id: str) -> list[list[str]]:
    aid = str(approval_id).strip()
    return [[f"yes:{aid}"], [f"no:{aid}"]]


def build_approval_inline_keyboard(buttons: list[list[str]]) -> InlineKeyboardMarkup | None:
    """Build Do it / Cancel keyboards when the confirm-buttons flag is on."""
    if not buttons or not nb_confirm_buttons_enabled():
        return None
    if not any(_CALLBACK_BOUND.fullmatch(label) for row in buttons for label in row):
        return None

    def _display(label: str) -> str:
        match = _CALLBACK_BOUND.fullmatch(label)
        if match is None:
            return label
        return _BUTTON_YES_LABEL if match.group(1).lower() in {"y", "yes"} else _BUTTON_NO_LABEL

    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(_display(label), callback_data=label) for label in row]
            for row in buttons
        ]
    )