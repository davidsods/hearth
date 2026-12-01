"""Runtime platform helpers (macOS vs CI/Linux development)."""

from __future__ import annotations

import platform
import sys


def is_macos() -> bool:
    """True when running on Darwin (Hearth's primary deployment target)."""
    return sys.platform == "darwin"


def platform_name() -> str:
    return platform.system()