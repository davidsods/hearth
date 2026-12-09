"""Dir-fd path checks for the HEA-91 preview."""

from __future__ import annotations

import os
import stat
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from hearth_nb.file_organize_display import quote_path_literal

_DENIED = {".hearth", ".ssh", ".nanobot", ".env", "test-bot.env", "telegram-bot-token"}
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class FileOrganizeValidationError(ValueError):
    """An unsafe or unavailable path in an organize preview."""


def default_organize_root_paths() -> list[Path]:
    parts = os.environ.get("HEARTH_FILE_SEARCH_ROOTS", "").split(",")
    roots = [Path(part.strip()).expanduser() for part in parts if part.strip()]
    if roots:
        return roots
    if sys.platform == "darwin":
        return [Path.home() / name for name in ("Downloads", "Desktop", "Documents")]
    raise FileOrganizeValidationError("No approved folders. Set HEARTH_FILE_SEARCH_ROOTS.")


@dataclass(frozen=True, slots=True)
class FileIdentity:
    dev: int
    ino: int
    size: int
    mtime_ns: int
    nlink: int


@dataclass(frozen=True, slots=True)
class PinnedRoots:
    paths: tuple[Path, ...]
    dir_fds: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class ResolvedFile:
    root_index: int
    rel_parts: tuple[str, ...]
    identity: FileIdentity


def _validate_parts(parts: tuple[str, ...]) -> None:
    for part in parts:
        lower = part.casefold()
        if (part in {"", ".", ".."} or "/" in part or "\\" in part or "\0" in part
                or lower in _DENIED or lower.endswith(".env")):
            raise FileOrganizeValidationError("That path is not allowed.")


def _walk(fd: int, parts: tuple[str, ...], handles: ExitStack) -> int:
    for part in parts:
        fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
        handles.callback(os.close, fd)
    return fd


def pin_organize_roots(roots: list[Path]) -> PinnedRoots:
    if not roots:
        raise FileOrganizeValidationError("No approved folders.")
    paths = tuple(path.expanduser().absolute() for path in roots)
    for path in paths:
        _validate_parts(path.parts[1:])
    with ExitStack() as pinned:
        fds = []
        for path in paths:
            try:
                with ExitStack() as walk:
                    anchor = os.open(path.anchor, _DIR_FLAGS)
                    walk.callback(os.close, anchor)
                    fd = os.dup(_walk(anchor, path.parts[1:], walk))
            except OSError as exc:
                raise FileOrganizeValidationError(
                    "I couldn't open an approved folder without following symlinks."
                ) from exc
            pinned.callback(os.close, fd)
            fds.append(fd)
        pinned.pop_all()
    return PinnedRoots(paths, tuple(fds))


def close_pinned_roots(pinned: PinnedRoots) -> None:
    for fd in pinned.dir_fds:
        os.close(fd)


@contextmanager
def _parent(pinned: PinnedRoots, index: int, parts: tuple[str, ...]):
    if not parts or not 0 <= index < len(pinned.dir_fds):
        raise FileOrganizeValidationError("That path is not allowed.")
    _validate_parts(parts)
    with ExitStack() as handles:
        try:
            fd = _walk(pinned.dir_fds[index], parts[:-1], handles)
        except OSError as exc:
            raise FileOrganizeValidationError(
                "I couldn't open the parent folder without following symlinks."
            ) from exc
        yield fd, parts[-1]


def resolve_existing_file(pinned: PinnedRoots, path: Path) -> ResolvedFile:
    for index, root in enumerate(pinned.paths):
        if path.is_relative_to(root):
            parts = path.relative_to(root).parts
            break
    else:
        raise FileOrganizeValidationError("I only organize files inside approved folders.")
    with _parent(pinned, index, parts) as (fd, name):
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise FileOrganizeValidationError(f"No file at {quote_path_literal(path)}.") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise FileOrganizeValidationError("I can only organize regular files without hard links.")
    identity = FileIdentity(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink)
    return ResolvedFile(index, parts, identity)


def assert_destination_available(
    pinned: PinnedRoots, *, root_index: int, dst_parts: tuple[str, ...]
) -> None:
    with _parent(pinned, root_index, dst_parts) as (fd, name):
        try:
            os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        raise FileOrganizeValidationError(
            f"Destination already exists: {quote_path_literal(name)}. Ask me to preview again."
        )
