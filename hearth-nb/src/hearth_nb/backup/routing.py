"""Deterministic backup / restore chat phrasing (HEA-105)."""

from __future__ import annotations

import re

_BACK_UP_HEARTH = re.compile(
    r"^\s*back\s+up\s+hearth\s*\.?\s*$",
    re.IGNORECASE,
)
_RESTORE_BACKUP = re.compile(
    r"^\s*restore\s+from\s+backup(?:\s+(?P<path>.+))?\s*\.?\s*$",
    re.IGNORECASE,
)


def user_message_requests_backup(text: str) -> bool:
    return bool(_BACK_UP_HEARTH.match(text.strip()))


def user_message_requests_restore_from_backup(text: str) -> bool:
    return bool(_RESTORE_BACKUP.match(text.strip()))


def restore_backup_path_from_message(text: str) -> str | None:
    m = _RESTORE_BACKUP.match(text.strip())
    if m is None:
        return None
    raw = (m.group("path") or "").strip()
    return raw or None