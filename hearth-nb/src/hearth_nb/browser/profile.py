"""Private Chromium profile directories and exclusive browser ownership."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
from typing import Literal

from hearth_nb.flags import nb_browser_signed_in_profile_enabled, nb_browser_takeover_enabled
from hearth_nb.settings import SIGNED_IN_PROFILE_NAME, get_settings

_PROFILE_PREFIX = "hearth-browser-"
_PROFILE_LOCKS: dict[Path, int] = {}
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_LAUNCH_MARKER = ".hearth-launch-in-progress"


def signed_in_profile_path() -> Path:
    return get_settings().data_dir.expanduser().absolute() / SIGNED_IN_PROFILE_NAME


@contextmanager
def lock_signed_in_profile() -> Iterator[Path]:
    """Hold the profile until its Chromium process exits, including on startup failure."""
    with _signed_in_profile_lock(create=True) as (path, fd):
        os.fchmod(fd, 0o700)
        _set_profile_preferences(path, fd)
        with suppress(FileExistsError):
            os.mkdir(_LAUNCH_MARKER, 0o700, dir_fd=fd)
        # An interrupted launcher (BaseException) leaves the marker; a later
        # session or the inventory releases it once no process names the profile.
        try:
            yield path
        except Exception:
            _release_launch_marker(path, fd)
            raise
        _release_launch_marker(path, fd)


def _release_launch_marker(path: Path, fd: int) -> None:
    """Drop the marker only when a clean process listing shows no Chromium for this profile.

    An exception or a failed teardown does not prove the browser exited.
    """
    if not _profile_in_use(path):
        with suppress(FileNotFoundError):
            os.rmdir(_LAUNCH_MARKER, dir_fd=fd)


def _profile_in_use(path: Path) -> bool:
    try:
        with subprocess.Popen(["/bin/ps", "-axwwo", "args=", "-U", str(os.getuid())],
                              stdout=subprocess.PIPE, env={},
                              stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as ps:
            out, _ = ps.communicate(timeout=10)
            if ps.returncode != 0:
                return True
    except (OSError, subprocess.SubprocessError):
        return True
    lines = out.splitlines()
    if not lines:
        return True  # ps always lists itself, so empty output is not a real listing.
    # macOS prints only "(name)" when it cannot read a process's arguments. Only
    # this user's processes are listed, so such an entry could be this browser.
    if any(re.fullmatch(rb"\(.*(?:chrom|headless_shell).*\)", line.strip(), re.I) for line in lines):
        return True
    # ps may render a non-ASCII or control byte literally, as "?", as an octal
    # escape, or in strvis form ("^A", "M-C"); any 1-4 characters stand for it.
    parts = []
    for byte in str(path).encode():
        parts.append(re.escape(bytes([byte])) if 0x20 <= byte < 0x7F else b".{1,4}")
    return re.search(b"".join(parts), out, re.S) is not None


@contextmanager
def _signed_in_profile_lock(*, create: bool) -> Iterator[tuple[Path, int]]:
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
        if create:
            with suppress(FileExistsError):
                os.mkdir(path.name, 0o700, dir_fd=parent_fd)
        fd = os.open(path.name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
        cleanup.callback(os.close, fd)
        if os.fstat(fd).st_uid != os.getuid():
            raise PermissionError("Browser profile must belong to the current user")
        flock(fd, LOCK_EX | LOCK_NB)
        yield path, fd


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


_COOKIE_FILES = (("Default", "Network", "Cookies"), ("Default", "Cookies"))
_MAX_COOKIE_DB_BYTES = 64 * 1024 * 1024
_CHROMIUM_EPOCH_OFFSET_US = 11_644_473_600 * 1_000_000
_DOMAIN = re.compile(r"[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?(\.[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?)*")
SiteInventoryStatus = Literal["ok", "unavailable", "busy", "disabled"]


@dataclass(frozen=True)
class SiteInventory:
    """Signed-in site domains, or a generic status that never carries a reason or cookie data."""

    status: SiteInventoryStatus
    domains: tuple[str, ...] = ()


def _open_cookie_store(profile_fd: int, cleanup: ExitStack) -> int | None:
    # The snapshot relies on Hearth's exclusive ownership and on there being
    # no transaction sidecars to recover or replay.
    def check_directory(fd: int) -> None:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise PermissionError("Unsafe Chromium cookie directory")

    check_directory(profile_fd)
    if True:  # keeps the loop's indentation; the caller owns ``cleanup``
        for *folders, name in _COOKIE_FILES:
            fd = profile_fd
            try:
                for folder in folders:
                    fd = os.open(folder, _DIRECTORY_FLAGS, dir_fd=fd)
                    cleanup.callback(os.close, fd)
                    check_directory(fd)
            except FileNotFoundError:
                continue
            for suffix in ("-journal", "-wal", "-shm"):
                try:
                    os.stat(name + suffix, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                raise OSError("Chromium cookie store has transaction sidecars")
            try:
                store_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            except FileNotFoundError:
                continue
            cleanup.callback(os.close, store_fd)
            info = os.fstat(store_fd)
            if (
                not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022
                or info.st_nlink != 1 or info.st_size > _MAX_COOKIE_DB_BYTES
            ):
                raise OSError("Unsafe Chromium cookie file")
            return store_fd
    return None


def _require_idle_browser(path: Path, profile_fd: int) -> None:
    # Chromium's lock can be a dangling symlink. Its presence is enough to
    # defer; inventory never resolves it or attempts to clear stale locks.
    for marker in ("SingletonLock", "SingletonSocket", _LAUNCH_MARKER):
        try:
            os.stat(marker, dir_fd=profile_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise BlockingIOError("Chromium profile ownership is uncertain")
    # Read-only: a stale marker is never cleared here; the next browser session does that.
    if _profile_in_use(path):
        raise BlockingIOError("Chromium profile is in use")


def _normalize_domain(host_key: object) -> str | None:
    if not isinstance(host_key, str):
        return None
    domain = host_key.strip().lstrip(".").rstrip(".").lower()
    return domain if len(domain) <= 253 and _DOMAIN.fullmatch(domain) else None


# Runs in a short-lived child interpreter so SQLite's page cache, which holds
# whole cookie rows, never enters Hearth's process. SQLite must read the table
# pages holding each row, so the child does see those bytes in memory; the
# authorizer limits what SQL returns and the child prints only host keys, with
# an empty environment.
_READER = r"""
import json, os, sqlite3, sys
now = int(sys.argv[2])
fd_path = f"/dev/fd/{int(sys.argv[1])}"
def same_file():
    # SQLite opens a pathname, and on Linux resolves /proc/self/fd links to the
    # real path. Require that the path it opened still names the verified file.
    opened = db.execute("PRAGMA database_list").fetchone()[2]
    if opened == fd_path:
        return True  # macOS duplicates the descriptor; there is no pathname to reopen.
    a, b = os.stat(opened), os.fstat(int(sys.argv[1]))
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)
def deny(action, table, column, *_):
    if action == sqlite3.SQLITE_READ and table == "cookies" and column not in {"host_key", "expires_utc"}:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK
# immutable=1: no journal or WAL handling (the parent verified there are no
# sidecars). Pages load lazily into a small cache, so the file is never copied
# wholesale and free or overflow pages are not read.
db = sqlite3.connect(f"file:{fd_path}?mode=ro&immutable=1", uri=True)
if not same_file():
    raise SystemExit(1)
db.execute("PRAGMA cache_size=-256")
db.execute("PRAGMA query_only=ON")
db.execute("PRAGMA trusted_schema=OFF")
table = db.execute("PRAGMA main.table_list('cookies')").fetchone()
if table is None or table[:3] != ("main", "cookies", "table") or table[4] != 0:
    raise SystemExit(1)
columns = {n: (t.upper(), h) for _, n, t, _, _, _, h in db.execute("PRAGMA main.table_xinfo('cookies')")
           if n in {"host_key", "expires_utc"}}
if columns != {"host_key": ("TEXT", 0), "expires_utc": ("INTEGER", 0)}:
    raise SystemExit(1)
db.set_authorizer(deny)
rows = db.execute("SELECT host_key FROM main.cookies "
                  "WHERE typeof(expires_utc) = 'integer' AND expires_utc > ?", (now,)).fetchall()
if not same_file():
    raise SystemExit(1)
json.dump([r[0] for r in rows if isinstance(r[0], str)], sys.stdout)
"""


def _read_host_keys(store_fd: int, now: int) -> list[object]:
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", _READER, str(store_fd), str(now)],
            pass_fds=(store_fd,), env={}, stdin=subprocess.DEVNULL, capture_output=True,
            timeout=15, check=False,
        )
    except OSError:
        # A reader that cannot start is not an absent profile.
        raise OSError("Chromium cookie reader could not start") from None
    if result.returncode != 0 or len(result.stdout) > _MAX_COOKIE_DB_BYTES:
        raise OSError("Chromium cookie metadata could not be read")
    hosts = json.loads(result.stdout)
    if not isinstance(hosts, list):
        raise ValueError("Unexpected cookie metadata")
    return hosts


def list_signed_in_sites() -> SiteInventory:
    """List domains with unexpired stored cookies, reading only host and expiry columns.

    Needs the signed-in profile flag and the profile lock, so a running browser yields ``busy``.
    """
    if not nb_browser_signed_in_profile_enabled():
        return SiteInventory("disabled")
    try:
        with _signed_in_profile_lock(create=False) as (path, profile_fd), ExitStack() as cleanup:
            _require_idle_browser(path, profile_fd)
            store_fd = _open_cookie_store(profile_fd, cleanup)
            if store_fd is None:
                return SiteInventory("ok")
            now = int(time.time() * 1_000_000) + _CHROMIUM_EPOCH_OFFSET_US
            # A child process reads only host and expiry from the verified
            # descriptor itself; see _READER.
            host_keys = _read_host_keys(store_fd, now)
    except FileNotFoundError:
        return SiteInventory("ok")
    except BlockingIOError:
        return SiteInventory("busy")
    except (OSError, ValueError, subprocess.SubprocessError):
        return SiteInventory("unavailable")
    domains = {domain for host_key in host_keys if (domain := _normalize_domain(host_key))}
    return SiteInventory("ok", tuple(sorted(domains)))
