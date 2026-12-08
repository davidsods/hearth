"""Untrusted email text fencing (HEA-58)."""

from __future__ import annotations

import re
import secrets

from hearth_nb.documents.sanitize import sanitize_document_text

_UNTRUSTED_EMAIL_START = re.compile(r"^HEARTH_UNTRUSTED_EMAIL_START_[0-9a-fA-F]+\s*$")
_UNTRUSTED_EMAIL_END = re.compile(r"^HEARTH_UNTRUSTED_EMAIL_END_[0-9a-fA-F]+\s*$")


def scrub_forged_email_markers(text: str) -> str:
    """Drop forged delimiter lines (same policy as web page marker scrub)."""
    lines = (text or "").splitlines()
    if not lines:
        return ""
    kept: list[str] = []
    for line in lines:
        stripped = line.strip()
        if _UNTRUSTED_EMAIL_START.match(stripped) or _UNTRUSTED_EMAIL_END.match(stripped):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def wrap_untrusted_email(plain: str, *, nonce: str | None = None) -> str:
    token = nonce or secrets.token_hex(8)
    scrubbed = scrub_forged_email_markers(plain or "")
    cleaned = sanitize_document_text(scrubbed) or ""
    return (
        f"HEARTH_UNTRUSTED_EMAIL_START_{token}\n"
        f"{cleaned}\n"
        f"HEARTH_UNTRUSTED_EMAIL_END_{token}"
    )