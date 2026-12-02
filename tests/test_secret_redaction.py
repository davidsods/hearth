"""Secret redaction for daemon logs (Telegram URLs, tokens, WhatsApp Bearer)."""

from __future__ import annotations

import logging
from io import StringIO

from hearth_daemon.logging_setup import RedactingFormatter, SecretRedactionFilter, configure_logging
from hearth_daemon.secret_redaction import redact_secrets

# Fake token-shaped values only — not real credentials.
_FAKE_BOT_SECRET = "AAFakeTestTokenForLoggingRedactionOnlyxxxxxxxx"
_FAKE_TOKEN = f"123456789:{_FAKE_BOT_SECRET}"
_FAKE_TELEGRAM_URL = (
    f"HTTP Request: GET https://api.telegram.org/bot{_FAKE_TOKEN}/getUpdates "
    '"HTTP/1.1 200 OK"'
)


def test_redact_secrets_strips_telegram_bot_url() -> None:
    redacted = redact_secrets(_FAKE_TELEGRAM_URL)
    assert _FAKE_BOT_SECRET not in redacted
    assert _FAKE_TOKEN not in redacted
    assert "bot<REDACTED>" in redacted


def test_redact_secrets_strips_bearer_and_access_token_query() -> None:
    raw = (
        "Authorization: Bearer EAAFakeMetaTokenForTestsOnly12345 "
        "GET https://graph.facebook.com/v21.0/1/messages?access_token=also_secret_value"
    )
    redacted = redact_secrets(raw)
    assert "EAAFakeMetaTokenForTestsOnly12345" not in redacted
    assert "also_secret_value" not in redacted
    assert "Bearer <REDACTED>" in redacted
    assert "access_token=<REDACTED>" in redacted


def test_log_record_with_fake_telegram_url_is_redacted() -> None:
    """Simulates httpx INFO lines on stderr (LaunchAgent log)."""
    stream = StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SecretRedactionFilter())
    handler.setFormatter(RedactingFormatter("%(message)s"))

    log = logging.getLogger("httpx.test_secret_redaction")
    log.handlers.clear()
    log.propagate = False
    log.addHandler(handler)
    log.setLevel(logging.INFO)

    log.info(_FAKE_TELEGRAM_URL)
    out = stream.getvalue()
    assert _FAKE_BOT_SECRET not in out
    assert _FAKE_TOKEN not in out
    assert "bot<REDACTED>" in out

    log.removeHandler(handler)


def test_configure_logging_attaches_redaction_filter() -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    configure_logging("INFO")
    assert root.handlers
    assert any(
        isinstance(f, SecretRedactionFilter) for f in root.handlers[0].filters
    )