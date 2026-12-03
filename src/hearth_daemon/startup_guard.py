"""Crash-loop backoff: pause the daemon instead of rapid KeepAlive restarts."""

from __future__ import annotations

import logging
import signal
import time
from pathlib import Path

from hearth_daemon.runtime_status import (
    FIX_OPEN_LOGS,
    MenuState,
    RuntimeStatusDocument,
    record_startup_event,
    should_enter_backoff,
    write_runtime_status,
)

logger = logging.getLogger(__name__)

_BACKOFF_SLEEP_SECONDS = 300


def _handle_stop(signum: int, frame: object) -> None:  # noqa: ARG001
    raise SystemExit(0)


def enter_backoff_hold(data_dir: Path, *, reason: str) -> None:
    """Block until SIGTERM after writing a clear needs-attention status."""
    doc = RuntimeStatusDocument(
        state=MenuState.NEEDS_ATTENTION,
        summary=reason,
        fix_action=FIX_OPEN_LOGS,
        fix_label="Open logs",
        crash_loop=True,
        backoff_active=True,
    )
    write_runtime_status(data_dir, doc)
    logger.error("%s", reason)
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _handle_stop)
        except (ValueError, OSError):
            pass
    while True:
        doc.backoff_active = True
        write_runtime_status(data_dir, doc)
        time.sleep(_BACKOFF_SLEEP_SECONDS)


def maybe_backoff_on_startup(data_dir: Path) -> None:
    """Record this start; hold if too many launches inside the crash window."""
    events = record_startup_event(data_dir)
    if not should_enter_backoff(events):
        return
    enter_backoff_hold(
        data_dir,
        reason=(
            "The daemon restarted too many times in two minutes and paused itself. "
            "Open logs or run a health check after fixing the underlying error."
        ),
    )