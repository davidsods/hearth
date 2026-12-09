"""Redact secrets and credentials from log text (stderr, crash JSON, etc.)."""

from __future__ import annotations

import re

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
_ENV_ASSIGNMENT = re.compile(r"(?i)\b(HEARTH_[A-Z0-9_]+)\s*=\s*[^\s#]+")
_GENERIC_SECRET = re.compile(
    r"(?i)(token|secret|password|api[_-]?key)\s*[:=]\s*(\S+)"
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
_DOCUMENT_NEEDLE_SEGMENT = re.compile(r"^[a-z]{2,12}$")


def is_document_needle_exempt_value(value: str) -> bool:
    """Preserve round-trip document needles like hearth-roundtrip-doc-txt in labeled lines."""
    if not value or len(value) > 40 or value.count("-") < 2:
        return False
    segments = value.split("-")
    if len(segments) < 3:
        return False
    return all(_DOCUMENT_NEEDLE_SEGMENT.fullmatch(part) for part in segments)


def _replace_generic_secret(match: re.Match[str]) -> str:
    label = match.group(1)
    value = match.group(2)
    if is_document_needle_exempt_value(value):
        return match.group(0)
    return f"{label}=<REDACTED>"


def redact_credentials(text: str) -> str:
    """Redact credentials while preserving contact details in local drafts."""
    redacted = text
    redacted = _TELEGRAM_BOT_URL.sub(r"\1bot\2:[REDACTED]", redacted)
    redacted = _TELEGRAM_BOT_PATH.sub(r"/bot\1:[REDACTED]", redacted)
    redacted = _BOTFATHER_TOKEN.sub(r"\1:[REDACTED]", redacted)
    redacted = _BEARER.sub("Bearer <REDACTED>", redacted)
    redacted = _ACCESS_TOKEN_QUERY.sub(r"\1<REDACTED>", redacted)
    redacted = _ENV_ASSIGNMENT.sub(r"\1=<REDACTED>", redacted)
    redacted = _GENERIC_SECRET.sub(_replace_generic_secret, redacted)
    redacted = _TAVILY_KEY.sub("<REDACTED>", redacted)
    return redacted


def redact_secrets(text: str) -> str:
    """Redact credentials and contact details from log text."""
    redacted = redact_credentials(text)
    redacted = _EMAIL.sub("<REDACTED_EMAIL>", redacted)
    redacted = _PHONE.sub("<REDACTED_PHONE>", redacted)
    return redacted