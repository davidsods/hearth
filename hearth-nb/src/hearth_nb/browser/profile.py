"""Dedicated Hearth browser profile directory (HEA-227)."""

from __future__ import annotations

import os
from pathlib import Path


def browser_profile_dir() -> Path:
    base = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
    path = base / "browser-profile"
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path