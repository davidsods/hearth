"""Manual, cooperative capacity reservations for synthetic QA on one Mac."""

import fcntl
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class NoSlotAvailable(RuntimeError):
    """No slot could be reserved in a single nonblocking pass."""


@contextmanager
def reserve_qa_slot(directory: Path) -> Iterator[int]:
    """Hold one numbered slot in an existing, explicitly shared local directory.

    All participants must use the same stable files. Never remove a busy file.
    Configuration and filesystem errors propagate rather than granting access.
    """
    if not directory.is_absolute():
        raise ValueError("Provide an absolute QA reservation directory")
    for number in (1, 2, 3):
        path = directory / f"qa-{number}.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("QA slot must be a regular file")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            yield number
            return
        finally:
            # Closing the descriptor releases flock. Keep the inode for all peers.
            os.close(fd)
    raise NoSlotAvailable("No QA slot available. Defer this check.")
