"""Ephemeral Playwright profile directories (HEA-227)."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path

_PROFILE_PREFIX = "hearth-browser-"
_PROFILE_LOCKS: dict[Path, int] = {}


def new_ephemeral_browser_profile_dir() -> Path:
    """Fresh profile per browser session so session restore cannot bypass routing."""
    # Publish the private directory to the sweep only after locking it.
    staged = Path(tempfile.mkdtemp(prefix=f".{_PROFILE_PREFIX}"))
    path = staged.with_name(staged.name[1:])
    fd = None
    try:
        os.chmod(staged, 0o700)
        fd = os.open(staged, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        flock(fd, LOCK_EX | LOCK_NB)
        if path.exists():
            raise FileExistsError(path)
        staged.rename(path)
    except OSError:
        if fd is not None:
            os.close(fd)
        staged.rmdir()
        raise
    _PROFILE_LOCKS[path] = fd
    return path


def remove_ephemeral_browser_profile_dir(path: Path | None) -> bool:
    if path is None:
        return True
    fd = _PROFILE_LOCKS.pop(path, None)
    try:
        for _ in range(2):
            try:
                shutil.rmtree(path)
                return True
            except OSError as exc:
                if isinstance(exc, FileNotFoundError) and not path.exists():
                    return True
                logging.getLogger(__name__).warning("Could not remove temporary browser profile %s: %s", path, exc)
        return False
    finally:
        if fd is not None:
            os.close(fd)


def cleanup_stale_browser_profiles() -> None:
    """Sweep profiles left behind by previous runs, including the old unmarked names."""
    for path in Path(tempfile.gettempdir()).glob(f"{_PROFILE_PREFIX}*"):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                if os.fstat(fd).st_uid == os.getuid():
                    flock(fd, LOCK_EX | LOCK_NB)
                    remove_ephemeral_browser_profile_dir(path)
            finally:
                os.close(fd)
        except OSError:
            continue
