"""Cross-process lock for sharing one Telethon StringSession (fcntl flock)."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path

ENV_LOCK_PATH = "HEARTH_TELETHON_SESSION_LOCK"
DEFAULT_LOCK_PATH = Path.home() / "hearth-workers/locks/telethon-session.lock"


def default_lock_path() -> Path:
    raw = os.environ.get(ENV_LOCK_PATH, "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_LOCK_PATH


class TelethonSessionLock:
    """Exclusive flock lock; hold from Telethon connect through disconnect."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = (path or default_lock_path()).expanduser()
        self._fd: int | None = None

    def try_acquire(self) -> bool:
        if self._fd is not None:
            return True
        parent = self.path.parent
        if not parent.is_dir():
            parent.mkdir(parents=True, mode=0o700)
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        fcntl.flock(self._fd, fcntl.LOCK_UN)
        os.close(self._fd)
        self._fd = None

    def held(self) -> bool:
        return self._fd is not None