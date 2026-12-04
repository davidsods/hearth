"""Secret redaction for daemon logs (Telegram URLs, tokens, WhatsApp Bearer)."""

from __future__ import annotations

import logging
from io import StringIO

from hearth_daemon.logging_setup import RedactingFormatter, SecretRedactionFilter, configure_logging
from hearth_daemon.secret_redaction import redact_secrets

# Fake token-shaped values only — not real credentials.
_FAKE_BOT_SECRET = "AAFakeTestTokenForLoggingRedactionOnlyxxxxxxxx"
_FAKE_BOT_ID = "123456789"
_FAKE_TOKEN = f"{_FAKE_BOT_ID}:{_FAKE_BOT_SECRET}"
_REDACTED_BOT = f"bot{_FAKE_BOT_ID}:[REDACTED]"
_FAKE_TELEGRAM_URL = (
    f"HTTP Request: GET https://api.telegram.org/bot{_FAKE_TOKEN}/getUpdates "
    '"HTTP/1.1 200 OK"'
)
_FAKE_TELEGRAM_URL_ENCODED = (
    f"HTTP Request: GET https://api.telegram.org/bot{_FAKE_BOT_ID}%3A{_FAKE_BOT_SECRET}"
    "/getFile?file_id=abc HTTP/1.1 200 OK"
)


def test_redact_secrets_strips_plain_telegram_bot_url() -> None:
    redacted = redact_secrets(_FAKE_TELEGRAM_URL)
    assert _FAKE_BOT_SECRET not in redacted
    assert _FAKE_TOKEN not in redacted
    assert _REDACTED_BOT in redacted


def test_redact_secrets_strips_url_encoded_telegram_bot_path() -> None:
    redacted = redact_secrets(_FAKE_TELEGRAM_URL_ENCODED)
    assert _FAKE_BOT_SECRET not in redacted
    assert f"bot{_FAKE_BOT_ID}%3A" not in redacted
    assert _REDACTED_BOT in redacted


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
    assert _REDACTED_BOT in out

    log.removeHandler(handler)


def test_exception_traceback_with_telegram_url_is_redacted() -> None:
    """Exception messages and tracebacks must not leak URL-encoded bot tokens."""
    stream = StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SecretRedactionFilter())
    handler.setFormatter(RedactingFormatter("%(message)s"))

    log = logging.getLogger("httpcore.test_secret_redaction_exc")
    log.handlers.clear()
    log.propagate = False
    log.addHandler(handler)
    log.setLevel(logging.ERROR)

    def boom() -> None:
        raise RuntimeError(_FAKE_TELEGRAM_URL_ENCODED)

    try:
        boom()
    except RuntimeError:
        log.exception("download failed")

    out = stream.getvalue()
    assert _FAKE_BOT_SECRET not in out
    assert _REDACTED_BOT in out

    log.removeHandler(handler)


def test_configure_logging_attaches_redaction_filter_on_root_and_handlers() -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    for f in list(root.filters):
        if isinstance(f, SecretRedactionFilter):
            root.removeFilter(f)

    configure_logging("INFO")
    assert root.handlers
    assert any(isinstance(f, SecretRedactionFilter) for f in root.filters)
    assert any(
        isinstance(f, SecretRedactionFilter) for f in root.handlers[0].filters
    )


def test_configure_logging_sets_httpx_httpcore_to_warning() -> None:
    for name in ("httpx", "httpcore", "urllib3"):
        logging.getLogger(name).setLevel(logging.NOTSET)

    configure_logging("DEBUG")

    for name in ("httpx", "httpcore", "urllib3"):
        assert logging.getLogger(name).level == logging.WARNING