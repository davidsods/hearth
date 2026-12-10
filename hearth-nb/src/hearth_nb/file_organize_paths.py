"""Dir-fd path policy and anchored file ops for HEA-91 (stdlib only)."""

from __future__ import annotations

import ctypes
import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from hearth_nb.file_organize_display import quote_path_literal
from hearth_nb.file_organize_errors import FileOrganizeValidationError

_TEST_ROOTS: list[Path] | None = None

_DENIED_DIR_CF = frozenset({".hearth", ".ssh", ".nanobot"})
_DENIED_BASE_CF = frozenset({".env", "test-bot.env", "telegram-bot-token"})
_O_DIR = os.O_RDONLY | os.O_DIRECTORY
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_STALE = "A file changed since the preview. Ask me to organize again."


def set_organize_roots_for_tests(roots: list[Path] | None) -> None:
    global _TEST_ROOTS
    _TEST_ROOTS = list(roots) if roots is not None else None


def default_organize_root_paths() -> list[Path]:
    if _TEST_ROOTS is not None:
        return list(_TEST_ROOTS)
    if sys.platform == "darwin":
        home = Path.home().resolve()
        return [home / n for n in ("Downloads", "Desktop", "Documents")]
    raise FileOrganizeValidationError(
        "I can't organize files yet: organize is only supported on macOS."
    )


@dataclass(frozen=True, slots=True)
class FileIdentity:
    dev: int
    ino: int
    size: int
    mtime_ns: int
    nlink: int


@dataclass(frozen=True, slots=True)
class RootIdentity:
    dev: int
    ino: int


@dataclass(frozen=True, slots=True)
class PinnedRoots:
    paths: tuple[Path, ...]
    dir_fds: tuple[int, ...]
    root_identities: tuple[RootIdentity, ...]


@dataclass(frozen=True, slots=True)
class ResolvedFile:
    root_index: int
    rel_parts: tuple[str, ...]
    identity: FileIdentity


def _cf(part: str) -> str:
    return part.casefold()


def _part_denied(name: str) -> bool:
    low = _cf(name)
    return low in _DENIED_DIR_CF or low in _DENIED_BASE_CF or low.endswith(".env")


def _parts_denied(parts: Iterable[str]) -> bool:
    return any(_part_denied(p) for p in parts)


def root_identity_from_stat(st: os.stat_result) -> RootIdentity:
    if stat.S_ISLNK(st.st_mode):
        raise FileOrganizeValidationError("Approved folder must not be a symlink.")
    if not stat.S_ISDIR(st.st_mode):
        raise FileOrganizeValidationError("Approved folder is not a directory.")
    return RootIdentity(int(st.st_dev), int(st.st_ino))


def assert_root_fd_matches(pinned: PinnedRoots, root_index: int) -> None:
    want = pinned.root_identities[root_index]
    st = os.fstat(pinned.dir_fds[root_index])
    got = root_identity_from_stat(st)
    if got.dev != want.dev or got.ino != want.ino:
        raise FileOrganizeValidationError("The approved folders changed. Please preview again.")


def identity_from_stat(st: os.stat_result) -> FileIdentity:
    if stat.S_ISLNK(st.st_mode):
        raise FileOrganizeValidationError("I won't follow symlinks for file changes.")
    if st.st_nlink > 1:
        raise FileOrganizeValidationError("I won't change hard-linked files.")
    if not stat.S_ISREG(st.st_mode):
        raise FileOrganizeValidationError("I can only organize regular files.")
    return FileIdentity(
        int(st.st_dev),
        int(st.st_ino),
        int(st.st_size),
        int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))),
        int(st.st_nlink),
    )


def identities_match(want: FileIdentity, got: FileIdentity) -> bool:
    return (
        want.dev == got.dev
        and want.ino == got.ino
        and want.size == got.size
        and want.mtime_ns == got.mtime_ns
    )


def _open_dir_nofollow(path: Path) -> int:
    if os.path.lexists(path) and os.path.islink(path):
        raise FileOrganizeValidationError("Approved folder must not be a symlink.")
    flags = _O_DIR | _O_NOFOLLOW
    try:
        return os.open(str(path), flags)
    except OSError as exc:
        raise FileOrganizeValidationError("I couldn't open an approved folder.") from exc


def pin_organize_roots(roots: Sequence[Path]) -> PinnedRoots:
    if not roots:
        raise FileOrganizeValidationError(
            "I can't organize files yet: I only use Downloads, Desktop, and Documents "
            "in your home folder."
        )
    paths: list[Path] = []
    fds: list[int] = []
    ids: list[RootIdentity] = []
    try:
        for raw in roots:
            expanded = raw.expanduser()
            if expanded.is_symlink() or os.path.islink(expanded):
                raise FileOrganizeValidationError("Approved folder must not be a symlink.")
            resolved = expanded.parent.resolve() / expanded.name
            if _parts_denied(resolved.parts):
                raise FileOrganizeValidationError("That folder path is not allowed.")
            paths.append(resolved)
            fd = _open_dir_nofollow(resolved)
            fds.append(fd)
            ids.append(root_identity_from_stat(os.fstat(fd)))
    except BaseException:
        for fd in fds:
            os.close(fd)
        raise
    return PinnedRoots(tuple(paths), tuple(fds), tuple(ids))


def close_pinned_roots(pinned: PinnedRoots) -> None:
    for fd in pinned.dir_fds:
        try:
            os.close(fd)
        except OSError:
            pass


def _pick_root_index(pinned: PinnedRoots, resolved: Path, *, must_exist: bool = True) -> int:
    for idx, root in enumerate(pinned.paths):
        try:
            rel = resolved.relative_to(root)
        except ValueError:
            continue
        if ".." in rel.parts:
            continue
        if _parts_denied(rel.parts):
            continue
        assert_root_fd_matches(pinned, idx)
        if not must_exist:
            return idx
        parent_fd, name = _open_parent_fd(pinned, idx, rel.parts)
        try:
            os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        finally:
            if parent_fd != pinned.dir_fds[idx]:
                os.close(parent_fd)
        return idx
    raise FileOrganizeValidationError(
        "I only organize files inside Downloads, Desktop, and Documents."
    )


def _rel_parts(pinned: PinnedRoots, root_index: int, path: Path) -> tuple[str, ...]:
    rel = path.relative_to(pinned.paths[root_index])
    parts = rel.parts
    if _parts_denied(parts) or ".." in parts:
        raise FileOrganizeValidationError("I won't change files outside your approved folders.")
    return parts


def _fstat_file(dir_fd: int, name: str) -> FileIdentity:
    return identity_from_stat(os.stat(name, dir_fd=dir_fd, follow_symlinks=False))


def _open_parent_fd(pinned, root_index, parts, *, created=None):
    if not parts or any(
        not p or p in {".", ".."} or "/" in p or _part_denied(p) for p in parts
    ):
        raise FileOrganizeValidationError("That path is not allowed.")
    assert_root_fd_matches(pinned, root_index)
    root_fd = fd = pinned.dir_fds[root_index]
    try:
        for index, part in enumerate(parts[:-1]):
            try:
                child = os.open(part, _O_DIR | _O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                if created is None:
                    raise
                os.mkdir(part, dir_fd=fd)
                child = os.open(part, _O_DIR | _O_NOFOLLOW, dir_fd=fd)
                st = os.fstat(child)
                created.append([parts[:index + 1], st.st_dev, st.st_ino])
            if fd != root_fd:
                os.close(fd)
            fd = child
        return fd, parts[-1]
    except BaseException:
        if fd != root_fd:
            os.close(fd)
        raise


def create_destination_parents(pinned, root_index, parts, created):
    fd, _ = _open_parent_fd(pinned, root_index, parts, created=created)
    if fd != pinned.dir_fds[root_index]:
        os.close(fd)


def remove_created_parents(pinned, root_index, created):
    for parts, dev, ino in reversed(created):
        try:
            fd, name = _open_parent_fd(pinned, root_index, tuple(parts))
            try:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if (st.st_dev, st.st_ino) == (dev, ino):
                    os.rmdir(name, dir_fd=fd)
            finally:
                if fd != pinned.dir_fds[root_index]:
                    os.close(fd)
        except OSError:
            # A missing, replaced, or nonempty directory should be left alone.
            continue


def _rename_noreplace(src, dst, *, src_dir_fd, dst_dir_fd):
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename, exclusive = libc.renameatx_np, 4  # RENAME_EXCL
    elif sys.platform == "linux" and hasattr(libc, "renameat2"):
        rename, exclusive = libc.renameat2, 1  # RENAME_NOREPLACE
    else:
        raise FileOrganizeValidationError("This system cannot safely move files.")
    if rename(src_dir_fd, os.fsencode(src), dst_dir_fd, os.fsencode(dst), exclusive):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def resolve_existing_file(pinned: PinnedRoots, path: Path) -> ResolvedFile:
    root_index = _pick_root_index(pinned, path)
    parts = _rel_parts(pinned, root_index, path)
    parent_fd, name = _open_parent_fd(pinned, root_index, parts)
    try:
        ident = _fstat_file(parent_fd, name)
    except FileNotFoundError as exc:
        raise FileOrganizeValidationError(
            f"No file at {quote_path_literal(path)}."
        ) from exc
    finally:
        if parent_fd != pinned.dir_fds[root_index]:
            os.close(parent_fd)
    return ResolvedFile(root_index, parts, ident)


def assert_destination_available(
    pinned: PinnedRoots,
    *,
    root_index: int,
    dst_parts: tuple[str, ...],
    allow_missing_parent: bool = False,
) -> None:
    try:
        parent_fd, name = _open_parent_fd(pinned, root_index, dst_parts)
    except FileNotFoundError:
        if allow_missing_parent:
            return
        raise
    try:
        try:
            os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        raise FileOrganizeValidationError(
            f"Destination already exists: {quote_path_literal(name)}. Ask me to preview again."
        )
    finally:
        if parent_fd != pinned.dir_fds[root_index]:
            os.close(parent_fd)


def _same_dev(pinned: PinnedRoots, a: int, b: int) -> bool:
    return os.stat(pinned.paths[a]).st_dev == os.stat(pinned.paths[b]).st_dev


def rename_resolved(
    pinned: PinnedRoots,
    src: ResolvedFile,
    dst_parts: tuple[str, ...],
    *,
    expected: FileIdentity,
) -> ResolvedFile:
    if dst_parts == src.rel_parts:
        return src
    got = resolve_existing_file(pinned, pinned.paths[src.root_index].joinpath(*src.rel_parts))
    if not identities_match(expected, got.identity):
        raise FileOrganizeValidationError(_STALE)
    assert_destination_available(pinned, root_index=src.root_index, dst_parts=dst_parts)
    dst_abs = pinned.paths[src.root_index].joinpath(*dst_parts)
    dst_root = _pick_root_index(pinned, dst_abs, must_exist=False)
    if dst_root != src.root_index:
        raise FileOrganizeValidationError(
            "I can't move files across approved roots in this version."
        )
    if os.stat(pinned.paths[src.root_index]).st_dev != os.stat(dst_abs.parent).st_dev:
        raise FileOrganizeValidationError(
            "I can't move files across disks in this version."
        )
    src_parent, src_name = _open_parent_fd(pinned, src.root_index, src.rel_parts)
    dst_parent, dst_name = _open_parent_fd(pinned, dst_root, dst_parts)
    try:
        _rename_noreplace(src_name, dst_name, src_dir_fd=src_parent, dst_dir_fd=dst_parent)
    finally:
        for fd in {src_parent, dst_parent} - {pinned.dir_fds[src.root_index]}:
            os.close(fd)
    return ResolvedFile(dst_root, dst_parts, expected)


def move_to_trash_resolved(
    pinned: PinnedRoots,
    trash_pin: PinnedRoots,
    src: ResolvedFile,
    *,
    expected: FileIdentity,
    trash_name: str,
) -> tuple[ResolvedFile, ResolvedFile]:
    got = resolve_existing_file(pinned, pinned.paths[src.root_index].joinpath(*src.rel_parts))
    if not identities_match(expected, got.identity):
        raise FileOrganizeValidationError(_STALE)
    if os.stat(pinned.paths[src.root_index]).st_dev != os.stat(trash_pin.paths[0]).st_dev:
        raise FileOrganizeValidationError(
            "I can't move files to Trash across disks in this version."
        )
    dst_parts = (trash_name,)
    assert_destination_available(trash_pin, root_index=0, dst_parts=dst_parts)
    src_parent, src_name = _open_parent_fd(pinned, src.root_index, src.rel_parts)
    dst_parent, dst_name = _open_parent_fd(trash_pin, 0, dst_parts)
    try:
        _rename_noreplace(
            src_name,
            dst_name,
            src_dir_fd=src_parent,
            dst_dir_fd=dst_parent,
        )
    finally:
        if src_parent != pinned.dir_fds[src.root_index]:
            os.close(src_parent)
        if dst_parent != trash_pin.dir_fds[0]:
            os.close(dst_parent)
    trash_file = ResolvedFile(0, dst_parts, expected)
    return src, trash_file


def restore_from_trash_resolved(
    trash_pin: PinnedRoots,
    file_pin: PinnedRoots,
    trash_parts: tuple[str, ...],
    dst: ResolvedFile,
    *,
    expected: FileIdentity,
) -> ResolvedFile:
    got = resolve_existing_file(trash_pin, trash_pin.paths[0].joinpath(*trash_parts))
    if not identities_match(expected, got.identity):
        raise FileOrganizeValidationError(_STALE)
    if os.stat(trash_pin.paths[0]).st_dev != os.stat(file_pin.paths[dst.root_index]).st_dev:
        raise FileOrganizeValidationError(
            "I can't restore files from Trash across disks in this version."
        )
    assert_destination_available(
        file_pin, root_index=dst.root_index, dst_parts=dst.rel_parts
    )
    src_parent, src_name = _open_parent_fd(trash_pin, 0, trash_parts)
    dst_parent, dst_name = _open_parent_fd(file_pin, dst.root_index, dst.rel_parts)
    try:
        _rename_noreplace(
            src_name,
            dst_name,
            src_dir_fd=src_parent,
            dst_dir_fd=dst_parent,
        )
    finally:
        if src_parent != trash_pin.dir_fds[0]:
            os.close(src_parent)
        if dst_parent != file_pin.dir_fds[dst.root_index]:
            os.close(dst_parent)
    return ResolvedFile(dst.root_index, dst.rel_parts, expected)
