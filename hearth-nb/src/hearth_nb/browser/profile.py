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
from ipaddress import IPv6Address
from pathlib import Path
from typing import Literal, NamedTuple

from hearth_nb.egress_hosts import normalize_egress_host
from hearth_nb.flags import nb_browser_signed_in_profile_enabled, nb_browser_takeover_enabled
from hearth_nb.settings import SIGNED_IN_PROFILE_NAME, get_settings

_PROFILE_PREFIX = "hearth-browser-"
_PROFILE_LOCKS: dict[Path, int] = {}
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def signed_in_profile_path() -> Path:
    return get_settings().data_dir.expanduser().absolute() / SIGNED_IN_PROFILE_NAME


@contextmanager
def lock_signed_in_profile() -> Iterator[Path]:
    """Hold the profile until its Chromium process exits, including on startup failure."""
    with _signed_in_profile_lock(create=True) as (path, fd):
        os.fchmod(fd, 0o700)
        _set_profile_preferences(path, fd)
        yield path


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


@dataclass(frozen=True)
class SiteInventory:
    """Domains or a generic status for callers of the local inventory."""
    status: Literal["ok", "disabled", "busy", "unavailable"]
    domains: tuple[str, ...] = ()


_MAX_COOKIE_DB_SIZE = 64 * 1024 * 1024
_CHROMIUM_EPOCH_US = 11_644_473_600_000_000
_DOMAIN = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?(?:\.[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?)*")


def _process_executable(pid: int) -> bytes:
    if sys.platform == "darwin":
        import ctypes

        # proc_pidpath reports the executable even when ps cannot read argv.
        buffer = ctypes.create_string_buffer(4096)
        if ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(pid, buffer, len(buffer)) <= 0:
            raise BlockingIOError("Cannot identify possible Playwright driver")
        return buffer.value
    return os.readlink(b"/proc/%d/exe" % pid)


def _process_snapshot() -> bytes:
    # Kernel command names contain neither argv nor the profile path.
    command = "ucomm" if sys.platform == "darwin" else "comm"
    return subprocess.run(
        ["/bin/ps", "-ww", "-U", str(os.getuid()), "-o", "pid=", "-o", f"{command}="],
        capture_output=True, stdin=subprocess.DEVNULL, env={}, timeout=3, check=True,
    ).stdout


def _require_idle_browser(fd: int) -> None:
    if any(_entry_exists(fd, name) for name in ("SingletonLock", "SingletonSocket", "SingletonCookie")):
        raise BlockingIOError("Chromium owns the profile")
    # Chromium or its Playwright driver can outlive Hearth's directory lock.
    rows = (line.split(maxsplit=1) for line in _process_snapshot().splitlines())
    processes = {int(pid): name.lower().strip(b"()") for pid, name in rows}
    if os.getpid() not in processes:
        raise BlockingIOError("Cannot verify browser ownership")
    override = os.environ.get("PLAYWRIGHT_NODEJS_PATH")
    driver_path = os.fsencode(Path(override).resolve()) if override else b""
    driver_names = {b"node", b"nodejs", os.path.basename(driver_path).lower()} - {b""}
    for pid, name in processes.items():
        if name.startswith((b"chromium", b"headless_shell", b"chrome-headless")):
            raise BlockingIOError("Chromium may own the profile")
        if name in driver_names:
            executable = _process_executable(pid)
            if executable.removesuffix(b" (deleted)").endswith(b"/playwright/driver/node") or executable == driver_path:
                raise BlockingIOError("Playwright may still be launching Chromium")


def _entry_exists(fd: int, name: str) -> bool:
    with suppress(FileNotFoundError):
        os.stat(name, dir_fd=fd, follow_symlinks=False)
        return True
    return False


def _owned_directory(fd: int) -> None:
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise PermissionError("Unsafe browser directory")


def _require_no_sidecars(fd: int) -> None:
    if any(_entry_exists(fd, "Cookies" + suffix) for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("Uncheckpointed cookie store")


def _read_signed_in_sites(profile_fd: int) -> tuple[str, ...]:
    _owned_directory(profile_fd)
    _require_idle_browser(profile_fd)
    with ExitStack() as cleanup:
        try:
            default = os.open("Default", _DIRECTORY_FLAGS, dir_fd=profile_fd)
        except FileNotFoundError:
            return ()
        cleanup.callback(os.close, default)
        _owned_directory(default)
        network = default
        with suppress(FileNotFoundError):
            network = os.open("Network", _DIRECTORY_FLAGS, dir_fd=default)
            cleanup.callback(os.close, network)
            _owned_directory(network)
        for folder in dict.fromkeys((network, default)):
            _require_no_sidecars(folder)
            try:
                fd = os.open("Cookies", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            except FileNotFoundError:
                continue
            cleanup.callback(os.close, fd)
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                    info.st_mode & 0o022 or info.st_nlink != 1 or info.st_size > _MAX_COOKIE_DB_SIZE):
                raise PermissionError("Unsafe cookie store")
            domains = _CookieMetadata(fd, info.st_size).domains(time.time_ns() // 1000 + _CHROMIUM_EPOCH_US)
            _require_no_sidecars(folder)
            current = os.stat("Cookies", dir_fd=folder, follow_symlinks=False)
            if not os.path.samestat(current, info) or (
                current.st_size, current.st_mtime_ns, current.st_ctime_ns
            ) != (info.st_size, info.st_mtime_ns, info.st_ctime_ns):
                raise ValueError("Cookie store changed during inventory")
            return domains
    return ()


def list_signed_in_sites() -> SiteInventory:
    """Read stored cookie domains and expiry under exclusive profile ownership."""
    if not nb_browser_signed_in_profile_enabled():
        return SiteInventory("disabled")
    try:
        with _signed_in_profile_lock(create=False) as (_, fd):
            return SiteInventory("ok", _read_signed_in_sites(fd))
    except BlockingIOError:
        return SiteInventory("busy")
    except (OSError, ValueError, subprocess.SubprocessError):
        return SiteInventory("unavailable")


class _Record(NamedTuple):
    start: int
    size: int
    local: int  # Bytes stored in the cell before the overflow link.


class _CookieMetadata:
    """Read exact byte ranges because Chromium's index lacks expiry.
    Record headers and overflow links skip cookie values. See https://sqlite.org/fileformat.html.
    """

    def __init__(self, fd: int, size: int):
        self.fd = fd
        self.size = size
        header = self.read(0, 100)
        self.page_size = int.from_bytes(header[16:18]) if header[16:18] != b"\x00\x01" else 65536
        self.usable = self.page_size - header[20]
        if (header[:16] != b"SQLite format 3\x00" or header[18:20] not in (b"\x01\x01", b"\x02\x02")
                or not 512 <= self.page_size <= 65536 or self.page_size & (self.page_size - 1)
                or self.usable < 480 or size % self.page_size or header[56:60] != b"\0\0\0\1"
                or header[24:28] != header[92:96] or int.from_bytes(header[28:32]) != size // self.page_size):
            raise ValueError("Unsupported cookie database header")

    def read(self, offset: int, length: int) -> bytes:
        if not 0 <= offset <= offset + length <= self.size:
            raise ValueError("Invalid cookie database offset")
        data = os.pread(self.fd, length, offset) if length else b""
        if len(data) != length:
            raise ValueError("Incomplete cookie database")
        return data

    def page(self, number: int) -> int:
        if not 1 <= number <= self.size // self.page_size:
            raise ValueError("Invalid page number")
        return (number - 1) * self.page_size

    def varint(self, offset: int, limit: int) -> tuple[int, int]:
        value = 0
        for width in (7,) * 8 + (8,):
            if offset >= limit:
                break
            byte = self.read(offset, 1)[0]
            offset += 1
            value = (value << width) | (byte & (255 if width == 8 else 127))
            if byte < 128 or width == 8:
                return value, offset
        raise ValueError("Truncated SQLite varint")

    def records(self, root: int) -> Iterator[_Record]:
        pending = [root]
        visited = set()
        while pending:
            number = pending.pop()
            if number in visited:
                raise ValueError("Repeated table page")
            visited.add(number)
            base = self.page(number)
            start = base + (100 if number == 1 else 0)
            header = self.read(start, 8)
            kind = header[0]
            if kind not in (5, 13):
                raise ValueError("Expected a SQLite table page")
            pointer_start = start + (12 if kind == 5 else 8)
            count = int.from_bytes(header[3:5])
            cell_start = int.from_bytes(header[5:7]) or 65536
            if not pointer_start + 2 * count <= base + cell_start <= base + self.usable:
                raise ValueError("Invalid SQLite cell area")
            pointers = self.read(pointer_start, 2 * count)
            cells = sorted(base + int.from_bytes(pointers[i:i + 2]) for i in range(0, len(pointers), 2))
            if kind == 5:
                pending.append(int.from_bytes(self.read(start + 8, 4)))
            for cell, end in zip(cells, cells[1:] + [base + self.usable]):
                if not base + cell_start <= cell < end or (kind == 5 and cell + 4 >= end):
                    raise ValueError("Invalid SQLite cell pointer")
                if kind == 5:
                    pending.append(int.from_bytes(self.read(cell, 4)))
                    continue
                size, rowid = self.varint(cell, end)
                _, payload = self.varint(rowid, end)
                local = size
                if size > self.usable - 35:
                    minimum = (self.usable - 12) * 32 // 255 - 23
                    local = minimum + (size - minimum) % (self.usable - 4)
                    if local > self.usable - 35:
                        local = minimum
                if not 0 < size <= self.size or payload + local + (4 if local < size else 0) > end:
                    raise ValueError("Invalid SQLite payload length")
                yield _Record(payload, size, local)

    def fields(self, record: _Record, count: int) -> list[tuple[int, int, int]]:
        length, offset = self.varint(record.start, record.start + record.local)
        end = record.start + length
        if not offset <= end <= record.start + record.local or length > count * 9 + 9:
            raise ValueError("Invalid SQLite record header")
        fields = []
        position = length
        while offset < end:
            serial, offset = self.varint(offset, end)
            if serial in (10, 11):
                raise ValueError("Reserved SQLite field type")
            size = (serial - 12) // 2 if serial >= 12 else (0, 1, 2, 3, 4, 6, 8, 8, 0, 0)[serial]
            fields.append((serial, position, size))
            position += size
        if len(fields) != count or position != record.size:
            raise ValueError("SQLite record does not match schema")
        return fields

    def field_bytes(self, record: _Record, offset: int, length: int) -> bytes:
        position, capacity, start = 0, record.local, record.start
        result = b""
        visited = {(record.start // self.page_size) + 1, 1}
        while length:
            within = max(0, offset - position)
            if within < capacity:
                count = min(length, capacity - within)
                result += self.read(start + within, count)
                offset += count
                length -= count
                if not length:
                    break
            link = start + capacity if position == 0 else start - 4
            number = int.from_bytes(self.read(link, 4))
            if number in visited:
                raise ValueError("Invalid overflow link")
            visited.add(number)
            position += capacity
            start, capacity = self.page(number) + 4, self.usable - 4
        return result

    def integer(self, record: _Record, field: tuple[int, int, int]) -> int:
        serial, offset, length = field
        if 1 <= serial <= 6:
            return int.from_bytes(self.field_bytes(record, offset, length), signed=True)
        if serial in (8, 9):
            return serial - 8
        raise ValueError("Expected a SQLite integer")

    def string(self, record: _Record, field: tuple[int, int, int], maximum: int) -> str:
        serial, offset, length = field
        if serial < 13 or not serial % 2 or length > maximum:
            raise ValueError("Expected a SQLite text field")
        return self.field_bytes(record, offset, length).decode("utf-8")

    def domains(self, now: int) -> tuple[str, ...]:
        for record in self.records(1):
            kind, name, _, root, sql = self.fields(record, 5)
            if self.string(record, kind, 8) != "table" or self.string(record, name, 255) != "cookies":
                continue
            schema = self.string(record, sql, 8192)
            match = re.fullmatch(r'CREATE TABLE\s+(?:"cookies"|cookies)\s*\(([^()]*?)'
                                 r'(?:,\s*UNIQUE\s*\([a-z_,\s]+\))?\)', schema, re.I)
            if not match:
                break
            column_pattern = (r"\s*([a-z_]\w*)\s+(text|integer|blob)(?:\s+not\s+null)?"
                              r"(?:\s+default\s+(?:[+-]?\d+|''))?\s*")
            declarations = [re.fullmatch(column_pattern, column) for column in match[1].lower().split(",")]
            if any(column is None for column in declarations):
                break
            types = dict(column.groups() for column in declarations if column)
            required = {"host_key": "text", "expires_utc": "integer", "value": "text", "encrypted_value": "blob"}
            if len(types) != len(declarations) or any(types.get(name) != kind for name, kind in required.items()):
                break
            columns = list(types)
            host_index, expiry_index = columns.index("host_key"), columns.index("expires_utc")
            root_page = self.integer(record, root)
            if root_page <= 1:
                break
            domains = set()
            for cookie in self.records(root_page):
                fields = self.fields(cookie, len(columns))
                if self.integer(cookie, fields[expiry_index]) > now:
                    host = normalize_egress_host(self.string(cookie, fields[host_index], 255).removeprefix("."))
                    if len(host) <= 253 and _DOMAIN.fullmatch(host):
                        domains.add(host)
                    elif ":" in host and "%" not in host:
                        with suppress(ValueError):
                            domains.add(str(IPv6Address(host)))
            return tuple(sorted(domains))
        raise ValueError("Unsupported Chromium cookie schema")
