"""PKCE and OAuth state helpers (stdlib only)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import urllib.parse


def generate_pkce_pair() -> tuple[str, str]:
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode("utf-8")).digest())
    return verifier, challenge


def generate_oauth_state() -> str:
    """>= 128 bits, single-use (checked with hmac.compare_digest)."""
    return _b64url(secrets.token_bytes(16))


def state_matches(expected: str, supplied: str | None) -> bool:
    if not expected or not supplied:
        return False
    return hmac.compare_digest(expected, supplied)


def parse_authorization_input(raw: str) -> tuple[str | None, str | None]:
    value = (raw or "").strip()
    if not value:
        return None, None
    if value.startswith("http://") or value.startswith("https://"):
        parsed = urllib.parse.urlparse(value)
        qs = urllib.parse.parse_qs(parsed.query)
        code = qs.get("code", [None])[0]
        state = qs.get("state", [None])[0]
        return code, state
    if "code=" in value:
        qs = urllib.parse.parse_qs(value)
        return qs.get("code", [None])[0], qs.get("state", [None])[0]
    return value, None


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")