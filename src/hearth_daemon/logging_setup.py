"""Logging helpers for the Hearth daemon."""

from __future__ import annotations

import logging
import sys

from hearth_daemon.secret_redaction import redact_secrets

# httpx/httpcore log full request URLs (including Telegram bot tokens) at INFO.
_NOISY_HTTP_LOGGERS = ("httpx", "httpcore", "urllib3")


class SecretRedactionFilter(logging.Filter):
    """Redact secrets from every log record before formatting (any logger name)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg)
        if record.args:
            record.args = tuple(
                redact_secrets(arg) if isinstance(arg, str) else arg for arg in record.args
            )
        return True


class RedactingFormatter(logging.Formatter):
    """Formatter that redacts secrets in the final formatted line (covers exception text)."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


def _attach_redaction(handler: logging.Handler) -> None:
    if not any(isinstance(f, SecretRedactionFilter) for f in handler.filters):
        handler.addFilter(SecretRedactionFilter())
    handler.setFormatter(
        RedactingFormatter(
            fmt="%(asctime)s %(levelname)s [%(name)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )


def _install_root_redaction(root: logging.Logger) -> None:
    if not any(isinstance(f, SecretRedactionFilter) for f in root.filters):
        root.addFilter(SecretRedactionFilter())


def _quiet_noisy_http_loggers() -> None:
    for name in _NOISY_HTTP_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def configure_logging(level: str = "INFO") -> None:
    """Configure root logging for console output with secret redaction on all handlers."""
    numeric = getattr(logging, level.upper(), None)
    if not isinstance(numeric, int):
        numeric = logging.INFO

    _quiet_noisy_http_loggers()

    root = logging.getLogger()
    _install_root_redaction(root)
    if root.handlers:
        root.setLevel(numeric)
        for handler in root.handlers:
            _attach_redaction(handler)
        return

    handler = logging.StreamHandler(sys.stderr)
    _attach_redaction(handler)
    root.addHandler(handler)
    root.setLevel(numeric)