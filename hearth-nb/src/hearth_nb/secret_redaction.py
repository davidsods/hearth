"""Redact secrets and credentials from log text (stderr, crash JSON, etc.)."""

from __future__ import annotations

import re
import threading

# Telegram Bot API embeds the token in the URL path: .../bot<chat_id>:<secret>/method
# httpx/httpcore may log the colon URL-encoded as %3A.
_TELEGRAM_BOT_URL = re.compile(
    r"(https?://api\.telegram\.org/)bot(\d+)(?:%3A|:)[A-Za-z0-9_-]+",
    re.IGNORECASE,
)
_TELEGRAM_BOT_PATH = re.compile(
    r"/bot(\d+)(?:%3A|:)[A-Za-z0-9_-]+",
    re.IGNORECASE,
)
# BotFather-shaped token (numeric id + secret segment), outside URL paths.
_BOTFATHER_TOKEN = re.compile(r"\b(\d{8,}):[A-Za-z0-9_-]{20,}\b")
_BEARER = re.compile(r"Bearer\s+\S+", re.IGNORECASE)
_ACCESS_TOKEN_QUERY = re.compile(r"(?i)(access_token=)[^&\s\"']+")
# Google OAuth token shapes (read-only connect / HEA-258).
_GOOGLE_ACCESS_TOKEN = re.compile(r"ya29\.[A-Za-z0-9._-]+")
_GOOGLE_REFRESH_TOKEN = re.compile(r"1//[A-Za-z0-9_-]{20,}")
_GOOGLE_CLIENT_SECRET = re.compile(r"GOCSPX-[A-Za-z0-9_-]+")
_GOOGLE_AUTH_CODE = re.compile(r"4/0[A-Za-z0-9_-]{20,}")
_OAUTH_CODE_QUERY = re.compile(r"(?i)((?:^|[?&\s])code=)[^&\s\"'#]+")
_OAUTH_STATE_QUERY = re.compile(r"(?i)((?:^|[?&\s])state=)[^&\s\"'#]+")
_CODE_VERIFIER_QUERY = re.compile(r"(?i)((?:^|[?&\s])code_verifier=)[^&\s\"']+")
_JSON_OAUTH_DOUBLE = re.compile(
    r'(?i)("(?:refresh_token|access_token|code_verifier|client_secret|code|state)"\s*:\s*")[^"]+(")'
)
_JSON_OAUTH_SINGLE = re.compile(
    r"(?i)('(?:refresh_token|access_token|code_verifier|client_secret|code|state)'\s*:\s*')[^']+(')"
)
_ENV_ASSIGNMENT = re.compile(r"(?i)\b(HEARTH_[A-Z0-9_]+)\s*=\s*[^\s#]+")
_GENERIC_SECRET = re.compile(
    r"(?i)(token|secret|password|api[_-]?key)\s*[:=]\s*\S+"
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# E.164 or classic US formatting — avoid ISO timestamps and numeric chat ids.
_TAVILY_KEY = re.compile(r"tvly-[A-Za-z0-9_-]{10,}")
_PHONE = re.compile(
    r"\+\d{10,15}(?![\w])"
    r"|"
    r"\(\d{3}\)\s*\d{3}[-.\s]?\d{4}"
    r"|"
    r"\b\d{3}[-.\s]\d{3}[-.\s]\d{4}\b"
)

_MIN_EXACT_SECRET_LEN = 6
_EXACT_SECRETS: set[str] = set()
_EXACT_LOCK = threading.Lock()


def register_exact_secret(value: str) -> None:
    """Register a live secret for exact-string redaction in logs and traces (process-local)."""
    cleaned = str(value).strip()
    if len(cleaned) < _MIN_EXACT_SECRET_LEN:
        return
    with _EXACT_LOCK:
        _EXACT_SECRETS.add(cleaned)


def unregister_exact_secret(value: str) -> None:
    """Stop exact-string redaction for ``value`` (for example after OAuth rotation)."""
    cleaned = str(value).strip()
    if not cleaned:
        return
    with _EXACT_LOCK:
        _EXACT_SECRETS.discard(cleaned)


def reset_exact_secrets_for_tests() -> None:
    """Clear the in-memory exact-secret registry (hermetic tests only)."""
    with _EXACT_LOCK:
        _EXACT_SECRETS.clear()


def _apply_exact_secrets(text: str) -> str:
    with _EXACT_LOCK:
        if not _EXACT_SECRETS:
            return text
        secrets = sorted(_EXACT_SECRETS, key=len, reverse=True)
    redacted = text
    for secret in secrets:
        if secret in redacted:
            redacted = redacted.replace(secret, "<REDACTED>")
    return redacted


def redact_credentials(text: str) -> str:
    """Redact credentials while preserving contact details in local drafts."""
    redacted = _apply_exact_secrets(text)
    redacted = _TELEGRAM_BOT_URL.sub(r"\1bot\2:[REDACTED]", redacted)
    redacted = _TELEGRAM_BOT_PATH.sub(r"/bot\1:[REDACTED]", redacted)
    redacted = _BOTFATHER_TOKEN.sub(r"\1:[REDACTED]", redacted)
    redacted = _BEARER.sub("Bearer <REDACTED>", redacted)
    redacted = _GOOGLE_ACCESS_TOKEN.sub("<REDACTED>", redacted)
    redacted = _GOOGLE_REFRESH_TOKEN.sub("<REDACTED>", redacted)
    redacted = _GOOGLE_CLIENT_SECRET.sub("<REDACTED>", redacted)
    redacted = _OAUTH_CODE_QUERY.sub(r"\1<REDACTED>", redacted)
    redacted = _OAUTH_STATE_QUERY.sub(r"\1<REDACTED>", redacted)
    redacted = _CODE_VERIFIER_QUERY.sub(r"\1<REDACTED>", redacted)
    redacted = _GOOGLE_AUTH_CODE.sub("<REDACTED>", redacted)
    redacted = _JSON_OAUTH_DOUBLE.sub(r"\1<REDACTED>\2", redacted)
    redacted = _JSON_OAUTH_SINGLE.sub(r"\1<REDACTED>\2", redacted)
    redacted = _ACCESS_TOKEN_QUERY.sub(r"\1<REDACTED>", redacted)
    redacted = _ENV_ASSIGNMENT.sub(r"\1=<REDACTED>", redacted)
    redacted = _GENERIC_SECRET.sub(r"\1=<REDACTED>", redacted)
    redacted = _TAVILY_KEY.sub("<REDACTED>", redacted)
    return _apply_exact_secrets(redacted)


def redact_secrets(text: str) -> str:
    """Redact credentials and contact details from log text."""
    redacted = redact_credentials(text)
    redacted = _EMAIL.sub("<REDACTED_EMAIL>", redacted)
    redacted = _PHONE.sub("<REDACTED_PHONE>", redacted)
    return redacted