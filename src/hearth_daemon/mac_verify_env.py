"""Mac verify preflight classifiers (testable without a live Mac UI)."""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class PreflightFailure:
    exit_code: int
    reason: str
    check: str


def check_battery_low(
    pmset_batt_text: str,
    *,
    threshold_percent: int = 30,
) -> PreflightFailure | None:
    """Return failure when on battery below threshold (unplugged)."""
    text = pmset_batt_text.strip()
    if not text:
        return None
    lowered = text.lower()
    if "now drawing from 'ac power'" in lowered or "now drawing from \"ac power\"" in lowered:
        return None
    if "battery" not in lowered and "internalbattery" not in lowered:
        return None
    match = re.search(r"(\d+)\s*%", text)
    if not match:
        return None
    pct = int(match.group(1))
    if pct < threshold_percent:
        return PreflightFailure(
            exit_code=13,
            check="battery",
            reason=f"on battery at {pct}% (plug in — threshold {threshold_percent}%)",
        )
    return None


def check_display_asleep_preflight_output(preflight_text: str, exit_code: int) -> PreflightFailure | None:
    if exit_code == 12:
        return PreflightFailure(exit_code=12, check="display", reason="display asleep")
    if "display is asleep" in preflight_text.lower() or "display asleep" in preflight_text.lower():
        return PreflightFailure(exit_code=12, check="display", reason="display asleep")
    return None


def check_locked_preflight(exit_code: int, preflight_text: str) -> PreflightFailure | None:
    if exit_code == 10:
        return PreflightFailure(exit_code=10, check="locked", reason="Mac locked (loginwindow)")
    if "loginwindow" in preflight_text.lower() and "locked" in preflight_text.lower():
        return PreflightFailure(exit_code=10, check="locked", reason="Mac locked (loginwindow)")
    return None


def check_permission_preflight(exit_code: int) -> PreflightFailure | None:
    if exit_code == 11:
        return PreflightFailure(
            exit_code=11,
            check="permission",
            reason="macOS permission dialog visible",
        )
    return None


def check_tg_probe(
    probe_output: str,
    exit_code: int,
) -> PreflightFailure | None:
    """Classify tg-drive probe (no messages sent)."""
    out = probe_output or ""
    lower = out.lower()
    if exit_code == 0 and "verdict=ok" in lower:
        return None
    if exit_code == 10 or "no-telegram-process" in lower:
        return PreflightFailure(
            exit_code=14,
            check="telegram",
            reason="Telegram is not running",
        )
    if exit_code == 20 or "cannot-bring-telegram-to-front" in lower:
        return PreflightFailure(
            exit_code=15,
            check="telegram",
            reason="Telegram not frontmost",
        )
    if "window-not-onscreen" in lower:
        return PreflightFailure(
            exit_code=15,
            check="telegram",
            reason=(
                "Telegram is running but its chat window is off-screen — open Telegram "
                "from the Dock and make sure the Hearth bot chat is visible"
            ),
        )
    if (
        "capture-all-black-offscreen" in lower
        or "ocr-empty-offscreen" in lower
        or "telegram-window-offscreen" in lower
        or exit_code == 21
        or ("onscreen=false" in lower and "verdict=ok" not in lower)
    ):
        return PreflightFailure(
            exit_code=15,
            check="telegram",
            reason=(
                "Telegram's chat window is off-screen or hidden — open Telegram from the Dock, "
                "bring it to this Space, and focus the Hearth bot chat"
            ),
        )
    if "capture-no-image" in lower or exit_code == 13:
        return PreflightFailure(
            exit_code=14,
            check="telegram",
            reason=(
                "Could not capture the Telegram window — grant Screen Recording for Terminal "
                "or tg-drive, then keep the Hearth bot chat visible"
            ),
        )
    if "ocr-empty" in lower or exit_code == 12:
        return PreflightFailure(
            exit_code=14,
            check="telegram",
            reason=(
                "Could not read the Telegram chat header — open the Hearth bot chat and keep "
                "its window visible on this display"
            ),
        )
    if "verdict=not_hearth_chat" in lower or exit_code == 4:
        return PreflightFailure(
            exit_code=14,
            check="telegram",
            reason="Telegram open but Hearth bot chat not active (open bot chat, header must show Hearth)",
        )
    if exit_code != 0:
        return PreflightFailure(
            exit_code=14,
            check="telegram",
            reason=f"Telegram probe failed (exit {exit_code})",
        )
    return PreflightFailure(
        exit_code=14,
        check="telegram",
        reason="Telegram probe did not confirm Hearth bot chat",
    )