"""Ephemeral Playwright profile directories (HEA-227)."""

from __future__ import annotations

import logging
import os
import shutil
import stat
import tempfile
from pathlib import Path

_PROFILE_PREFIX = "hearth-browser-"


def new_ephemeral_browser_profile_dir() -> Path:
    """Fresh profile per browser session so session restore cannot bypass routing."""
    path = Path(tempfile.mkdtemp(prefix=f"{_PROFILE_PREFIX}{os.getpid()}-"))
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


def cleanup_stale_browser_profiles() -> None:
    """Sweep profiles left behind by previous runs, including the old unmarked names."""
    for path in Path(tempfile.gettempdir()).glob(f"{_PROFILE_PREFIX}*"):
        try:
            info = path.lstat()
            if info.st_uid != os.getuid() or not stat.S_ISDIR(info.st_mode):
                continue
            pid, separator, _ = path.name.removeprefix(_PROFILE_PREFIX).partition("-")
            if separator and pid.isascii() and pid.isdecimal() and int(pid) > 0:
                os.kill(int(pid), 0)
                continue  # Another Hearth process may still be using the profile.
        except (ProcessLookupError, OverflowError):
            pass
        except OSError:
            continue
        remove_ephemeral_browser_profile_dir(path)
