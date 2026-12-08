"""Hash identifiers for logs — never log bodies or raw addresses."""

from __future__ import annotations

import hashlib


def hash_recipient(value: str) -> str:
    digest = hashlib.sha256(value.strip().lower().encode("utf-8")).hexdigest()
    return digest[:16]