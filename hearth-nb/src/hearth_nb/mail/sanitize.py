"""Untrusted email text fencing (HEA-58)."""

from __future__ import annotations

import secrets

from hearth_nb.documents.sanitize import sanitize_document_text


def wrap_untrusted_email(plain: str, *, nonce: str | None = None) -> str:
    token = nonce or secrets.token_hex(8)
    cleaned = sanitize_document_text(plain or "")
    return (
        f"HEARTH_UNTRUSTED_EMAIL_START_{token}\n"
        f"{cleaned}\n"
        f"HEARTH_UNTRUSTED_EMAIL_END_{token}"
    )