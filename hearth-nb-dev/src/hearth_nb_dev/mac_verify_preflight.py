"""Classify macOS Notification Center OCR for hearth-mac-verify preflight."""

from __future__ import annotations

from typing import Literal

NoticeKind = Literal["background_items_informational", "permission_prompt", "unknown"]

_BACKGROUND_TITLE_MARKERS = (
    "background items",
    "background item",
    "app background activity",
    "background activity",
)
_BACKGROUND_BODY_HINTS = (
    "can run in the background",
    "login items",
)

# Real TCC / privacy prompts (never auto-dismissed by verify).
_PERMISSION_MARKERS = (
    "would like",
    "wants to",
    "wants access",
    "requesting access",
    "grant access",
    "allow access",
    "full disk access",
    "accessibility access",
    "automation",
    "screen recording",
    "microphone",
    "camera",
    "contacts",
    "calendars",
    "reminders",
    "photos",
    "input monitoring",
    "don't allow",
    "do not allow",
    "not now",
    "open system settings",
    "privacy & security",
    "privacy and security",
)


def normalize_ocr_text(text: str) -> str:
    return " ".join(text.lower().split())


def _has_background_activity_body_pair(norm: str) -> bool:
    return "can run in the background" in norm and "login items" in norm


def _has_background_activity_title(norm: str) -> bool:
    return any(m in norm for m in _BACKGROUND_TITLE_MARKERS)


def is_background_items_informational(text: str) -> bool:
    norm = normalize_ocr_text(text)
    if _has_background_activity_body_pair(norm):
        return True
    if not _has_background_activity_title(norm):
        return False
    return any(m in norm for m in _BACKGROUND_BODY_HINTS)


def is_permission_prompt(text: str) -> bool:
    if is_background_items_informational(text):
        return False
    norm = normalize_ocr_text(text)
    if any(m in norm for m in _PERMISSION_MARKERS):
        return True
    # Standalone Allow / Don't Allow chips — not the Login Items informational banner.
    if "allow" in norm and not _has_background_activity_body_pair(norm):
        return True
    return False


def classify_notification_ocr(lines: list[str]) -> NoticeKind:
    if not lines:
        return "unknown"
    combined = "\n".join(lines)
    if is_background_items_informational(combined):
        return "background_items_informational"
    if is_permission_prompt(combined):
        return "permission_prompt"
    return "unknown"


BACKGROUND_ITEMS_WARN = (
    "WARN: macOS Background Items notice visible (informational; dismiss when convenient)"
)