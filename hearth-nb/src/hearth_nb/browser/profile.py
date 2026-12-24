"""Ephemeral Playwright profile directories (HEA-227)."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from contextlib import ExitStack, suppress
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path

_PROFILE_PREFIX = "hearth-browser-"
_PROFILE_LOCKS: dict[Path, int] = {}


def new_ephemeral_browser_profile_dir() -> Path:
    """Fresh profile per browser session so session restore cannot bypass routing."""
    # Publish the private directory to the sweep only after locking it.
    with tempfile.TemporaryDirectory(prefix=f".{_PROFILE_PREFIX}") as name, ExitStack() as cleanup:
        staged = Path(name)
        path = staged.with_name(staged.name[1:])
        os.chmod(staged, 0o700)
        fd = os.open(staged, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        cleanup.callback(os.close, fd)
        flock(fd, LOCK_EX | LOCK_NB)
        if path.exists():
            raise FileExistsError(path)
        staged.rename(path)
        _PROFILE_LOCKS[path] = fd
        cleanup.pop_all()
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
        with suppress(OSError), ExitStack() as cleanup:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            cleanup.callback(os.close, fd)
            if os.fstat(fd).st_uid == os.getuid():
                flock(fd, LOCK_EX | LOCK_NB)
                remove_ephemeral_browser_profile_dir(path)
