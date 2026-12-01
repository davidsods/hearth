"""Local, opt-in crash and error reporting (no network uploads)."""

from __future__ import annotations

import json
import logging
import re
import sys
import traceback
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hearth_daemon import __version__

logger = logging.getLogger(__name__)

_REDACT_RULES: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"(?i)\b(HEARTH_[A-Z0-9_]+)\s*=\s*[^\s#]+"),
        r"\1=[REDACTED]",
    ),
    (re.compile(r"(?i)(token|secret|password|api[_-]?key)\s*[:=]\s*\S+"), r"\1=[REDACTED]"),
    (re.compile(r"Bearer\s+\S+", re.IGNORECASE), "Bearer [REDACTED]"),
    (re.compile(r"\b\d{8,}:[A-Za-z0-9_-]{20,}\b"), "[REDACTED_BOT_TOKEN]"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[REDACTED_EMAIL]"),
    (re.compile(r"\+?\d[\d\s().-]{8,}\d"), "[REDACTED_PHONE]"),
]


def redact_text(text: str) -> str:
    """Strip likely secrets and PII from free-form log or traceback text."""
    redacted = text
    for pattern, replacement in _REDACT_RULES:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def crash_reports_dir(data_dir: Path) -> Path:
    return Path(data_dir) / "crash-reports"


def _prune_old_reports(directory: Path, *, max_files: int) -> None:
    if max_files < 1:
        return
    reports = sorted(directory.glob("crash-*.json"), key=lambda p: p.stat().st_mtime)
    while len(reports) > max_files:
        oldest = reports.pop(0)
        try:
            oldest.unlink(missing_ok=True)
        except OSError:
            logger.debug("Could not remove old crash report %s", oldest)


def build_report_payload(
    exc: BaseException,
    *,
    origin: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return {
        "product": "hearth-daemon",
        "version": __version__,
        "timestamp": datetime.now(UTC).isoformat(),
        "origin": origin,
        "exception_type": type(exc).__name__,
        "message": redact_text(str(exc)),
        "traceback": redact_text(tb),
        "extra": extra or {},
    }


def record_error(
    data_dir: Path,
    exc: BaseException,
    *,
    enabled: bool,
    max_files: int,
    origin: str,
    extra: dict[str, Any] | None = None,
) -> Path | None:
    """
    Append a redacted JSON crash report under ``<data_dir>/crash-reports/``.

    Returns the written path, or ``None`` when reporting is disabled.
    """
    if not enabled:
        return None

    directory = crash_reports_dir(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = directory / f"crash-{stamp}-{type(exc).__name__}.json"
    payload = build_report_payload(exc, origin=origin, extra=extra)

    try:
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        _prune_old_reports(directory, max_files=max_files)
        logger.info("Wrote local crash report to %s (not uploaded)", path)
        return path
    except OSError as write_err:
        logger.warning("Failed to write crash report: %s", write_err)
        return None


def install_unhandled_exception_hook(
    data_dir: Path,
    *,
    enabled: bool,
    max_files: int,
) -> None:
    """Log uncaught exceptions (outside the CLI's main try/except) to local reports."""
    if not enabled:
        return

    previous = sys.excepthook

    def _hook(exc_type: type[BaseException], exc: BaseException, tb: object) -> None:
        if exc_type is KeyboardInterrupt:
            previous(exc_type, exc, tb)
            return
        record_error(
            data_dir,
            exc,
            enabled=True,
            max_files=max_files,
            origin="sys.excepthook",
        )
        previous(exc_type, exc, tb)

    sys.excepthook = _hook


def install_asyncio_exception_handler(
    data_dir: Path,
    *,
    enabled: bool,
    max_files: int,
) -> None:
    """Record asyncio loop exceptions locally when opt-in reporting is enabled."""
    if not enabled:
        return

    import asyncio

    loop = asyncio.get_running_loop()

    def _handler(_loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        exc = context.get("exception")
        if isinstance(exc, BaseException):
            record_error(
                data_dir,
                exc,
                enabled=True,
                max_files=max_files,
                origin="asyncio",
                extra={"context": redact_text(str(context.get("message", "")))},
            )
        else:
            logger.error("Asyncio error: %s", redact_text(str(context)))

    loop.set_exception_handler(_handler)