"""Ephemeral Playwright profile directories (HEA-227)."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from pathlib import Path
from threading import Timer


def new_ephemeral_browser_profile_dir() -> Path:
    """Fresh profile per browser session so session restore cannot bypass routing."""
    path = Path(tempfile.mkdtemp(prefix="hearth-browser-"))
    os.chmod(path, 0o700)
    return path


def remove_ephemeral_browser_profile_dir(path: Path | None) -> bool:
    if path is None:
        return True
    for _ in range(2):
        try:
            shutil.rmtree(path)
            return True
        except OSError as exc:
            if isinstance(exc, FileNotFoundError) and not path.exists():
                return True
            logging.getLogger(__name__).warning("Could not remove temporary browser profile %s: %s", path, exc)
    return False


def retry_profile_removal(path: Path, delay: float = 1) -> None:
    def retry() -> None:
        if not remove_ephemeral_browser_profile_dir(path):
            retry_profile_removal(path, min(delay * 2, 60))

    timer = Timer(delay, retry)
    timer.daemon = True  # Keep only the path alive, independently of the turn and its event loop.
    timer.start()
