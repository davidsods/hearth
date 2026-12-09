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
_TOKEN_QUERY = re.compile(r"(?i)([?&]token=)[^&\s\"']+")
_ENV_ASSIGNMENT = re.compile(r"(?i)\b(HEARTH_[A-Z0-9_]+)\s*=\s*[^\s#]+")
# Labeled credentials only when the value matches a known secret shape (not ordinary doc text).
_LABELED_CREDENTIAL = re.compile(
    r"(?i)(token|secret|password|api[_-]?key)\s*[:=]\s*"
    r"(?:"
    r"sk-[A-Za-z0-9_-]+"
    r"|ghp_[A-Za-z0-9]+"
    r"|github_pat_[A-Za-z0-9_]+"
    r"|xox[A-Za-z0-9-]+"
    r"|AKIA[0-9A-Z]{16}"
    r"|ASIA[0-9A-Z]{16}"
    r"|\d+:[A-Za-z0-9_-]{35}"
    r"|eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
    r"|\S{20,}(?=[^\s]*(?-i:[a-z]))(?=[^\s]*(?:(?-i:\d)|(?-i:[A-Z])))"
    r")"
)
_PRIVATE_KEY_BLOCK = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
    re.DOTALL,
)
_STANDALONE_JWT = re.compile(
    r"\beyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"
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


def redact_credentials(text: str) -> str:
    """Redact credentials while preserving contact details in local drafts."""
    redacted = text
    redacted = _TELEGRAM_BOT_URL.sub(r"\1bot\2:[REDACTED]", redacted)
    redacted = _TELEGRAM_BOT_PATH.sub(r"/bot\1:[REDACTED]", redacted)
    redacted = _BOTFATHER_TOKEN.sub(r"\1:[REDACTED]", redacted)
    redacted = _BEARER.sub("Bearer <REDACTED>", redacted)
    redacted = _ACCESS_TOKEN_QUERY.sub(r"\1<REDACTED>", redacted)
    redacted = _TOKEN_QUERY.sub(r"\1<REDACTED>", redacted)
    redacted = _ENV_ASSIGNMENT.sub(r"\1=<REDACTED>", redacted)
    redacted = _PRIVATE_KEY_BLOCK.sub("<REDACTED_PRIVATE_KEY>", redacted)
    redacted = _STANDALONE_JWT.sub("<REDACTED>", redacted)
    redacted = _LABELED_CREDENTIAL.sub(r"\1=<REDACTED>", redacted)
    redacted = _TAVILY_KEY.sub("<REDACTED>", redacted)
    return redacted


def redact_secrets(text: str) -> str:
    """Redact credentials and contact details from log text."""
    redacted = redact_credentials(text)
    redacted = _EMAIL.sub("<REDACTED_EMAIL>", redacted)
    redacted = _PHONE.sub("<REDACTED_PHONE>", redacted)
    return redacted