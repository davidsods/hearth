"""Untrusted Google Calendar field fencing (HEA-258)."""

from __future__ import annotations

import re
import secrets

from hearth_nb.documents.sanitize import sanitize_document_text

_START = re.compile(r"^HEARTH_UNTRUSTED_CALENDAR_START_[0-9a-fA-F]+\s*$")
_END = re.compile(r"^HEARTH_UNTRUSTED_CALENDAR_END_[0-9a-fA-F]+\s*$")


def scrub_forged_calendar_markers(text: str) -> str:
    lines = (text or "").splitlines()
    if not lines:
        return ""
    kept: list[str] = []
    for line in lines:
        stripped = line.strip()
        if _START.match(stripped) or _END.match(stripped):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def wrap_untrusted_calendar_text(plain: str, *, nonce: str | None = None) -> str:
    token = nonce or secrets.token_hex(8)
    scrubbed = scrub_forged_calendar_markers(plain or "")
    cleaned = sanitize_document_text(scrubbed) or ""
    return (
        f"HEARTH_UNTRUSTED_CALENDAR_START_{token}\n"
        f"{cleaned}\n"
        f"HEARTH_UNTRUSTED_CALENDAR_END_{token}"
    )