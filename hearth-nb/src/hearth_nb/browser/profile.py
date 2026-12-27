"""Private Chromium profile directories and exclusive browser ownership."""

from __future__ import annotations

import json
import logging
import os
import shutil
import stat
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path

from hearth_nb.flags import nb_browser_takeover_enabled
from hearth_nb.settings import SIGNED_IN_PROFILE_NAME, get_settings

_PROFILE_PREFIX = "hearth-browser-"
_PROFILE_LOCKS: dict[Path, int] = {}
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def signed_in_profile_path() -> Path:
    return get_settings().data_dir.expanduser().absolute() / SIGNED_IN_PROFILE_NAME


@contextmanager
def lock_signed_in_profile() -> Iterator[Path]:
    """Hold the profile until its Chromium process exits, including on startup failure."""
    path = signed_in_profile_path()
    if ".." in path.parts:
        raise ValueError("Browser profile path contains a parent traversal")
    with ExitStack() as cleanup:
        parent_fd = os.open(path.anchor, _DIRECTORY_FLAGS)
        cleanup.callback(os.close, parent_fd)
        for part in path.parts[1:-1]:
            parent_fd = os.open(part, _DIRECTORY_FLAGS, dir_fd=parent_fd)
            cleanup.callback(os.close, parent_fd)
            ancestor = os.fstat(parent_fd)
            if ancestor.st_uid not in (0, os.getuid()) or (
                ancestor.st_mode & 0o022 and not ancestor.st_mode & stat.S_ISVTX
            ):
                raise PermissionError("Browser profile ancestors must be protected from other users")
        parent = os.fstat(parent_fd)
        if parent.st_uid != os.getuid() or parent.st_mode & 0o022:
            raise PermissionError("Hearth data directory must be controlled by the current user")
        with suppress(FileExistsError):
            os.mkdir(path.name, 0o700, dir_fd=parent_fd)
        fd = os.open(path.name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
        cleanup.callback(os.close, fd)
        if os.fstat(fd).st_uid != os.getuid():
            raise PermissionError("Browser profile must belong to the current user")
        flock(fd, LOCK_EX | LOCK_NB)
        os.fchmod(fd, 0o700)
        _set_profile_preferences(path, fd)
        yield path


def _set_profile_preferences(path: Path, fd: int) -> None:
    """Disable credential saving and tab restore before either browser opens the profile."""
    with suppress(FileExistsError):
        os.mkdir("Default", 0o700, dir_fd=fd)
    with ExitStack() as cleanup:
        default_fd = os.open("Default", _DIRECTORY_FLAGS, dir_fd=fd)
        cleanup.callback(os.close, default_fd)
        prefs = {}
        try:
            prefs_fd = os.open("Preferences", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=default_fd)
        except FileNotFoundError:
            pass
        else:
            with os.fdopen(prefs_fd, encoding="utf-8") as file:
                if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                    raise OSError("Invalid Chromium preferences file")
                prefs = json.load(file)
        prefs["credentials_enable_service"] = False
        prefs.setdefault("profile", {}).update(password_manager_enabled=False, exit_type="Normal")
        if nb_browser_takeover_enabled():
            prefs.setdefault("autofill", {}).update(profile_enabled=False, credit_card_enabled=False)
        prefs.setdefault("session", {})["restore_on_startup"] = 5  # Open a new tab.
        # Chromium restores pinned tabs independently, even with about:blank on the command line.
        prefs["pinned_tabs"] = []
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path / "Default",
                                         delete=False) as file:
            cleanup.callback(Path(file.name).unlink, missing_ok=True)
            json.dump(prefs, file)
        os.replace(Path(file.name).name, "Preferences", src_dir_fd=default_fd, dst_dir_fd=default_fd)


def new_ephemeral_browser_profile_dir() -> Path:
    """Fresh profile per browser session so session restore cannot bypass routing."""
    # Publish the private directory to the sweep only after locking it.
    with tempfile.TemporaryDirectory(prefix=f".{_PROFILE_PREFIX}") as name, ExitStack() as cleanup:
        staged = Path(name)
        path = staged.with_name(staged.name[1:])
        os.chmod(staged, 0o700)
        fd = os.open(staged, _DIRECTORY_FLAGS)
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
            fd = os.open(path, _DIRECTORY_FLAGS)
            cleanup.callback(os.close, fd)
            if os.fstat(fd).st_uid == os.getuid():
                flock(fd, LOCK_EX | LOCK_NB)
                remove_ephemeral_browser_profile_dir(path)
