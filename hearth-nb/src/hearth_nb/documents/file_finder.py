"""HEA-548: synchronous read-only component. No routing or model interaction."""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import sys
import time
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from hearth_nb.documents.limits import DOCUMENT_MAX_BYTES_DEFAULT, DOCUMENT_MAX_PAGES_DEFAULT
from hearth_nb.file_read_turn import _opened_path
from hearth_nb.tools import file_search as fs


class _SearchTimeout(TimeoutError):
    def __init__(self):
        super().__init__("Search limit reached. Narrow the folder or filters.")


@dataclass(frozen=True)
class Match:
    path: Path
    size: int
    modified_ns: int


@dataclass(frozen=True)
class Report:
    matches: tuple[Match, ...]
    duplicates: tuple[tuple[Match, ...], ...]
    skipped: int

    @property
    def reclaimable_bytes(self) -> int:
        """Logical bytes beyond one copy per group, not physical disk blocks."""
        return sum(group[0].size * (len(group) - 1) for group in self.duplicates)


def _permitted(path: Path, roots: list[Path]) -> bool:
    if not path.is_absolute() or any(p.startswith(".") for p in path.parts):
        return False
    if not any(path.is_relative_to(root) for root in roots):
        return False
    home = Path.home().resolve()
    if path.is_relative_to(home / "Library"):
        return False
    return fs.path_allowed_for_read(path, roots) == path


def _snapshot(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def _checked(path, roots, *, expected=None):
    """Authorize the descriptor before listing a directory or reading any bytes."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags | (os.O_DIRECTORY if expected is None else 0))
    try:
        opened = _opened_path(fd)
        info = os.fstat(fd)
        if opened != path or not _permitted(opened, roots):
            raise PermissionError("Outside the allowed folder")
        if not os.path.samestat(info, opened.stat(follow_symlinks=False)):
            raise OSError("Path changed")
        if expected is not None and (
            not stat.S_ISREG(info.st_mode) or _snapshot(info) != _snapshot(expected)
        ):
            raise OSError("File changed")
        yield fd
        if _snapshot(os.fstat(fd)) != _snapshot(info):
            raise OSError("Source changed during search")
        if expected is None:
            opened = _opened_path(fd)
            if opened != path or not _permitted(opened, roots):
                raise PermissionError("Outside the allowed folder")
            if not os.path.samestat(info, opened.stat(follow_symlinks=False)):
                raise OSError("Path changed")
    finally:
        os.close(fd)


_PDF_MATCH = """
import sys

from pypdf import PdfReader

with open(int(sys.argv[1]), "rb") as stream:
    reader = PdfReader(stream)
    if reader.is_encrypted or len(reader.pages) > int(sys.argv[2]):
        sys.exit(1)
    text = "\\n".join(page.extract_text() for page in reader.pages)
    needle = sys.stdin.buffer.read().decode("utf-8")
    print("1" if needle in text.casefold() else "0")
"""


def _content_matches(fd: int, suffix: str, size: int, needle: str, deadline: float) -> bool:
    if size > DOCUMENT_MAX_BYTES_DEFAULT:
        raise ValueError("Content exceeds document limit")
    if suffix in fs._TEXT_SUFFIXES:
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return needle in stream.read(size).decode("utf-8").casefold()
    if suffix == ".pdf":
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _SearchTimeout()
        # Pass the authorized descriptor. On timeout run() kills and reaps the parser.
        try:
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-c", _PDF_MATCH, str(fd), str(DOCUMENT_MAX_PAGES_DEFAULT)],
                pass_fds=(fd,), input=needle.encode("utf-8"), stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=remaining, check=False,
            )
        except subprocess.TimeoutExpired:
            raise _SearchTimeout() from None
        if result.returncode or result.stdout not in (b"0\n", b"1\n"):
            raise ValueError("Unreadable PDF")
        return result.stdout == b"1\n"
    raise ValueError("Unsupported content")


def find_files(
    folder: Path, *, extension: str | None = None, over_bytes: int | None = None,
    since_ns: int | None = None, before_ns: int | None = None,
    contains: str | None = None, duplicates: bool = False,
) -> Report:
    """Search a canonical absolute folder. Dates are [since, before).

    Exclude symlinks, hidden paths and nonregular files. Count unreadable child
    directories and unreadable, unsupported or multiply linked files as skipped.
    Abort on root errors or budget exhaustion.
    """
    if not fs.file_search_enabled():
        raise PermissionError("File search disabled")
    roots = fs.expand_search_roots()
    if not _permitted(folder, roots):
        raise PermissionError("Choose an allowed folder")
    if since_ns is not None and before_ns is not None and since_ns >= before_ns:
        raise ValueError("Invalid time window")
    if over_bytes is not None and over_bytes < 0:
        raise ValueError("Invalid size")
    suffix = None if extension is None else "." + extension.casefold().lstrip(".")
    if suffix == "." or (contains is not None and not contains.strip()):
        raise ValueError("Empty filter")
    needle = None if contains is None else contains.casefold()

    deadline = time.monotonic() + fs.WALK_MAX_WALL_SEC
    scanned = skipped = 0
    pending = [folder]
    selected = {}
    sizes = defaultdict(list)

    def check_budget():
        if scanned > fs.WALK_MAX_ENTRIES_SCANNED or time.monotonic() > deadline:
            raise _SearchTimeout()

    while pending:
        directory = pending.pop()
        child_directories = []
        directory_matches = {}
        try:
            with _checked(directory, roots) as fd, os.scandir(fd) as entries:
                for entry in entries:
                    scanned += 1
                    check_budget()
                    path = directory / entry.name
                    try:
                        if entry.is_symlink() or not _permitted(path, roots):
                            continue
                        info = entry.stat(follow_symlinks=False)
                        if stat.S_ISDIR(info.st_mode):
                            child_directories.append(path)
                            continue
                        if not stat.S_ISREG(info.st_mode):
                            continue
                        ext = path.suffix.casefold()
                        if (suffix and ext != suffix
                                or over_bytes is not None and info.st_size <= over_bytes
                                or since_ns is not None and info.st_mtime_ns < since_ns
                                or before_ns is not None and info.st_mtime_ns >= before_ns):
                            continue
                        if info.st_nlink != 1:
                            skipped += 1
                            continue
                        if needle is not None:
                            with _checked(path, roots, expected=info) as source:
                                if not _content_matches(source, ext, info.st_size, needle, deadline):
                                    continue
                        match = Match(path, info.st_size, info.st_mtime_ns)
                        directory_matches[match] = info
                    except _SearchTimeout:
                        raise
                    except (OSError, ValueError):
                        skipped += 1
        except _SearchTimeout:
            raise
        except OSError:
            if directory == folder:
                raise
            skipped += 1
            continue

        pending.extend(child_directories)
        selected.update(directory_matches)
        for match in directory_matches:
            sizes[match.size].append(match)

    groups = defaultdict(list)
    if duplicates:
        for bucket in sizes.values():
            if len(bucket) < 2:
                continue
            for match in bucket:
                check_budget()
                digest = hashlib.sha256()
                try:
                    with _checked(match.path, roots, expected=selected[match]) as source:
                        while chunk := os.read(source, 256 * 1024):
                            check_budget()
                            digest.update(chunk)
                except _SearchTimeout:
                    raise
                except OSError:
                    skipped += 1
                    del selected[match]
                    continue
                groups[match.size, digest.digest()].append(match)
    check_budget()

    def ordered(rows):
        return tuple(sorted(rows, key=lambda row: row.path))

    copies = [ordered(g) for g in groups.values() if len(g) > 1]
    return Report(ordered(selected), tuple(sorted(copies, key=lambda g: g[0].path)), skipped)
