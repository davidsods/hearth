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
_BOTFATHER_TOKEN = re.compile(
    r"(?<!\d)(\d{8,}):[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"
)
_BEARER = re.compile(r"Bearer\s+\S+", re.IGNORECASE)
_CREDENTIAL_QUERY = re.compile(
    r"(?i)([?&])("
    r"access_token|refresh_token|id_token|api_key|apikey|apitoken|authtoken|"
    r"token|key|secret|secretkey|password|passwd|pwd|auth|authorization|"
    r"clientsecret|apisecret|privatekey|sig|signature|session|sessionid|"
    r"sessionkey|sessiontoken|sid|code|authcode|authorizationcode|"
    r"awsaccesskeyid|accesstoken|oauthtoken|oauthverifier|jwt|xapikey|"
    r"xauthtoken|xcsrftoken|csrftoken"
    r")=([^&\s\"']+)"
)
_ENV_ASSIGNMENT = re.compile(r"(?i)\b(HEARTH_[A-Z0-9_]+)\s*=\s*[^\s#]+")
_PRIVATE_KEY_BLOCK = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
    re.DOTALL,
)
_STANDALONE_JWT = re.compile(
    r"(?<![A-Za-z0-9_-])"
    r"eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
    r"(?![A-Za-z0-9_-])"
)
_KNOWN_CREDENTIAL_VALUE = re.compile(
    r"(?is)^(?:"
    r"sk-(?:proj-)?[a-z0-9_-]+"
    r"|ghp_[a-z0-9]+"
    r"|gho_[a-z0-9]+"
    r"|github_pat_[a-z0-9_]+"
    r"|xox[a-z0-9-]+"
    r"|akia[0-9a-z]{16}"
    r"|asia[0-9a-z]{16}"
    r"|aiza[a-z0-9_-]{35}"
    r"|\d+:[a-z0-9_-]{20,35}"
    r"|eyJ[a-z0-9_-]+\.eyJ[a-z0-9_-]+\.[a-z0-9_-]+"
    r"|[a-z0-9/+=]{40}"
    r")$"
)
_LABELED_VALUE = r"(?:\"([^\"]*)\"|'([^']*)'|([^&\s\"']+))"
_LABELED_ALWAYS = re.compile(
    r"(?i)(password|passwd|pwd|secret)\s*[:=]\s*" + _LABELED_VALUE
)
_LABELED_TOKEN_OR_KEY = re.compile(
    r"(?i)(token|api[_-]?key|key)\s*[:=]\s*" + _LABELED_VALUE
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
_HIGH_ENTROPY_MAX_LEN = 200


def _labeled_value(groups: tuple[str | None, ...]) -> str:
    return next((part for part in groups if part is not None), "")


def _is_dictionary_like_word(value: str) -> bool:
    if not value or len(value) > 80:
        return False
    return bool(re.fullmatch(r"[a-z][a-z0-9-]*", value))


def _is_high_entropy_secret(value: str) -> bool:
    if len(value) < 20 or len(value) > _HIGH_ENTROPY_MAX_LEN:
        return False
    has_lower = False
    has_upper_or_digit = False
    for char in value:
        if char.islower():
            has_lower = True
        elif char.isdigit() or char.isupper():
            has_upper_or_digit = True
    return has_lower and has_upper_or_digit


def _value_looks_like_credential(value: str) -> bool:
    if not value:
        return False
    if _KNOWN_CREDENTIAL_VALUE.match(value) is not None:
        return True
    if _is_dictionary_like_word(value):
        return False
    return _is_high_entropy_secret(value)


def _replace_always_labeled(match: re.Match[str]) -> str:
    return f"{match.group(1)}=<REDACTED>"


def _replace_token_or_key_labeled(match: re.Match[str]) -> str:
    label = match.group(1)
    value = _labeled_value((match.group(2), match.group(3), match.group(4)))
    if _value_looks_like_credential(value):
        return f"{label}=<REDACTED>"
    return match.group(0)


def redact_credentials(text: str) -> str:
    """Redact credentials while preserving contact details in local drafts."""
    redacted = text
    redacted = _TELEGRAM_BOT_URL.sub(r"\1bot\2:[REDACTED]", redacted)
    redacted = _TELEGRAM_BOT_PATH.sub(r"/bot\1:[REDACTED]", redacted)
    redacted = _BOTFATHER_TOKEN.sub(r"\1:[REDACTED]", redacted)
    redacted = _BEARER.sub("Bearer <REDACTED>", redacted)
    redacted = _CREDENTIAL_QUERY.sub(r"\1\2=<REDACTED>", redacted)
    redacted = _ENV_ASSIGNMENT.sub(r"\1=<REDACTED>", redacted)
    redacted = _PRIVATE_KEY_BLOCK.sub("<REDACTED_PRIVATE_KEY>", redacted)
    redacted = _STANDALONE_JWT.sub("<REDACTED>", redacted)
    redacted = _LABELED_ALWAYS.sub(_replace_always_labeled, redacted)
    redacted = _LABELED_TOKEN_OR_KEY.sub(_replace_token_or_key_labeled, redacted)
    redacted = _TAVILY_KEY.sub("<REDACTED>", redacted)
    return redacted


def redact_secrets(text: str) -> str:
    """Redact credentials and contact details from log text."""
    redacted = redact_credentials(text)
    redacted = _EMAIL.sub("<REDACTED_EMAIL>", redacted)
    redacted = _PHONE.sub("<REDACTED_PHONE>", redacted)
    return redacted