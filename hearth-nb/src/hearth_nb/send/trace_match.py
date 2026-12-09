"""Match a redacted send trace to a known prompt without storing the prompt."""

from __future__ import annotations

import hmac
import os
import secrets
import tempfile
from pathlib import Path

SEND_TRACE_USER_MESSAGE = "[send request redacted]"
SEND_TRACE_MATCH_EVENT = "send.request_match"
_KEY_SIZE = 32
# Use letters to keep numeric chat-ID redaction from changing a digest.
_DIGEST_ALPHABET = str.maketrans("0123456789abcdef", "abcdefghijklmnop")


def send_trace_match(
    db_path: Path, trace_id: str, message: str, *, create: bool = False
) -> str | None:
    """Use a local key beside the trace DB and a different digest for each turn."""
    key_path = db_path.with_name(f"{db_path.name}.send-match-key")
    try:
        if create and not key_path.exists():
            # Publish a complete mode-0600 key atomically, even across writers.
            with tempfile.NamedTemporaryFile(dir=key_path.parent) as staging:
                staging.write(secrets.token_bytes(_KEY_SIZE))
                staging.flush()
                try:
                    os.link(staging.name, key_path)
                except FileExistsError:
                    pass
        key = key_path.read_bytes()
    except OSError:
        return None
    if len(key) != _KEY_SIZE:
        return None
    payload = f"{trace_id}\0{message.strip()}".encode("utf-8")
    return hmac.digest(key, payload, "sha256").hex().translate(_DIGEST_ALPHABET)
