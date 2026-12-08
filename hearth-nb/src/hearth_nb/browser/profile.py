"""Ephemeral Playwright profile directories (HEA-227)."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path


def new_ephemeral_browser_profile_dir() -> Path:
    """Fresh profile per browser session so session restore cannot bypass routing."""
    path = Path(tempfile.mkdtemp(prefix="hearth-browser-"))
    os.chmod(path, 0o700)
    return path


def remove_ephemeral_browser_profile_dir(path: Path | None) -> None:
    if path is None:
        return
    try:
        shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass