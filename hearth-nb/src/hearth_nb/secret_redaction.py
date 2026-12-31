"""Redact secrets and credentials from log text (stderr, crash JSON, etc.)."""

from __future__ import annotations

import re
import threading
from collections import OrderedDict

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

# Replies to the owner: "password: open Settings" is prose, "token=abc" is machine syntax.
_LABELLED_VALUE = re.compile(
    r"(?i)(token|secret|password|(api[ _-]?key))([\"'`*_]*\s*[:=][\"'`*_]*\s*[\"'`*_]*)(\S+)"
)
_KEY_PREFIX = re.compile(r"(?<![A-Za-z])(?:(?:sk|pk|rk)[-_]|gh[opsur]_|github_pat_|glpat-|xox[a-z]-|AKIA|AIza|eyJ)")
_UUID = re.compile(r"(?i)[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
_LONG_RUN = re.compile(r"[A-Za-z0-9]{16,}")
_BEARER_VALUE = re.compile(r"(Bearer)\s+(\S+)", re.IGNORECASE)

_MIN_EXACT_SECRET_LEN = 6
_MAX_URL_PATH_SECRETS = 128
_EXACT_SECRETS: set[str] = set()
_URL_PATH_SECRETS: OrderedDict[str, re.Pattern[str]] = OrderedDict()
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


def register_url_path_secret(value: str) -> None:
    """Mask a recent path credential in literal and percent-encoded text."""
    # Redaction applies to all text, where short values often occur on their own.
    if len(value) < _MIN_EXACT_SECRET_LEN:
        return
    with _EXACT_LOCK:
        if value in _URL_PATH_SECRETS:
            _URL_PATH_SECRETS.move_to_end(value)
            return
        pieces = []
        for char in value:
            encoded = "".join(f"%{byte:02X}" for byte in char.encode())
            pieces.append(rf"(?:{re.escape(char)}|(?i:{encoded}))")
        _URL_PATH_SECRETS[value] = re.compile("".join(pieces))
        if len(_URL_PATH_SECRETS) > _MAX_URL_PATH_SECRETS:
            _URL_PATH_SECRETS.popitem(last=False)


def reset_exact_secrets_for_tests() -> None:
    """Clear the in-memory exact-secret registry (hermetic tests only)."""
    with _EXACT_LOCK:
        _EXACT_SECRETS.clear()
        _URL_PATH_SECRETS.clear()


def _apply_exact_secrets(text: str) -> str:
    with _EXACT_LOCK:
        path_secrets = [_URL_PATH_SECRETS[key] for key in sorted(_URL_PATH_SECRETS, key=len, reverse=True)]
        secrets = sorted(_EXACT_SECRETS, key=len, reverse=True)
    redacted = text
    for pattern in path_secrets:
        redacted = pattern.sub("<REDACTED>", redacted)
    for secret in secrets:
        if secret in redacted:
            redacted = redacted.replace(secret, "<REDACTED>")
    return redacted


def _looks_like_credential(value: str) -> bool:
    """True for key-shaped values; false for words, short codes and dashed labels such as HX-1."""
    return bool(
        _KEY_PREFIX.search(value)
        or _UUID.search(value)
        or any(re.search(r"\d", run) and re.search(r"[A-Za-z]", run) for run in _LONG_RUN.findall(value))
    )


def _mask_labelled_value(match: re.Match[str]) -> str:
    label, api_key, separator, value = match.groups()
    if (
        "=" in separator
        or _looks_like_credential(value)
        or (api_key and len(value) >= 8 and re.search(r"\d", value))
    ):
        return f"{label}=<REDACTED>"
    return match[0]


def _mask_bearer_value(match: re.Match[str]) -> str:
    value = match[2].rstrip(".,;:!?)\"'")
    if len(value) >= 16 or (len(value) >= 8 and re.search(r"[\d_.-]", value)):
        return "Bearer <REDACTED>"
    return match[0]


def _redact_known_credentials(text: str) -> str:
    """Values that are credentials by shape or registration, whatever the words around them."""
    redacted = _apply_exact_secrets(text)
    redacted = _TELEGRAM_BOT_URL.sub(r"\1bot\2:[REDACTED]", redacted)
    redacted = _TELEGRAM_BOT_PATH.sub(r"/bot\1:[REDACTED]", redacted)
    return _BOTFATHER_TOKEN.sub(r"\1:[REDACTED]", redacted)


def _redact_oauth_and_env(text: str) -> str:
    redacted = _GOOGLE_ACCESS_TOKEN.sub("<REDACTED>", text)
    redacted = _GOOGLE_REFRESH_TOKEN.sub("<REDACTED>", redacted)
    redacted = _GOOGLE_CLIENT_SECRET.sub("<REDACTED>", redacted)
    redacted = _OAUTH_CODE_QUERY.sub(r"\1<REDACTED>", redacted)
    redacted = _OAUTH_STATE_QUERY.sub(r"\1<REDACTED>", redacted)
    redacted = _CODE_VERIFIER_QUERY.sub(r"\1<REDACTED>", redacted)
    redacted = _GOOGLE_AUTH_CODE.sub("<REDACTED>", redacted)
    redacted = _JSON_OAUTH_DOUBLE.sub(r"\1<REDACTED>\2", redacted)
    redacted = _JSON_OAUTH_SINGLE.sub(r"\1<REDACTED>\2", redacted)
    redacted = _ACCESS_TOKEN_QUERY.sub(r"\1<REDACTED>", redacted)
    return _ENV_ASSIGNMENT.sub(r"\1=<REDACTED>", redacted)


def redact_credentials(text: str) -> str:
    """Redact credentials while preserving contact details in local drafts."""
    redacted = _BEARER.sub("Bearer <REDACTED>", _redact_known_credentials(text))
    redacted = _GENERIC_SECRET.sub(r"\1=<REDACTED>", _redact_oauth_and_env(redacted))
    redacted = _TAVILY_KEY.sub("<REDACTED>", redacted)
    return _apply_exact_secrets(redacted)


def redact_reply(text: str) -> str:
    """Redact credentials from text shown to the owner, and keep the answer they asked for.

    Contact details and prose such as "Verification token: HX-1" stay. Never use this for
    logs or traces: those go through :func:`redact_secrets`.
    """
    redacted = _BEARER_VALUE.sub(_mask_bearer_value, _redact_known_credentials(text))
    redacted = _LABELLED_VALUE.sub(_mask_labelled_value, _redact_oauth_and_env(redacted))
    redacted = _TAVILY_KEY.sub("<REDACTED>", redacted)
    return _apply_exact_secrets(redacted)


def redact_secrets(text: str) -> str:
    """Redact credentials and contact details from log text."""
    redacted = redact_credentials(text)
    redacted = _EMAIL.sub("<REDACTED_EMAIL>", redacted)
    redacted = _PHONE.sub("<REDACTED_PHONE>", redacted)
    return redacted
