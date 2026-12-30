"""HEA-418: prepare and save approved PDFs locally for later browser integration."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
import time
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from pypdf import PdfReader
from pypdf.errors import PyPdfError

MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024
APPROVAL_TTL_SECONDS = 600
DOWNLOADS_DIRNAME = "downloads"
_PDF_TYPE = "application/pdf"
_MAX_STEM = 80
_UNSAFE = re.compile(r"[^A-Za-z0-9 _-]+")
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class DownloadRefused(Exception):
    """The save was refused; the message is plain enough to show the user."""


@dataclass(frozen=True)
class DownloadPlan:
    filename: str
    content_type: str
    size: int
    folder: str
    payload_sha256: bytes


def sanitize_pdf_name(raw: str) -> str:
    """Return a plain ``name.pdf``; refuse anything that is not a PDF name."""
    name = unicodedata.normalize("NFKC", str(raw or "")).replace("\\", "/").rsplit("/", 1)[-1].strip()
    stem, dot, ext = name.rpartition(".")
    if not dot or ext.lower() != "pdf":
        raise DownloadRefused("Only PDF files can be saved.")
    stem = re.sub(r"\s+", " ", _UNSAFE.sub("_", stem)).strip(" _-")[:_MAX_STEM].strip(" _-")
    if not stem:
        raise DownloadRefused("That file name has nothing safe to keep.")
    return f"{stem}.pdf"


def prepare_download_plan(
    data_dir: Path, filename: str, content_type: str, size: int, *, payload_sha256: bytes,
) -> DownloadPlan:
    """Describe an offer with a digest from the trusted payload source. Creates nothing."""
    if str(content_type or "").split(";", 1)[0].strip().lower() != _PDF_TYPE:
        raise DownloadRefused("Only PDF files can be saved.")
    if type(size) is not int or size <= 0:
        raise DownloadRefused("The file size is unknown, so it cannot be saved.")
    if size > MAX_DOWNLOAD_BYTES:
        raise DownloadRefused(f"That file is larger than the {MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB limit.")
    if type(payload_sha256) is not bytes or len(payload_sha256) != hashlib.sha256().digest_size:
        raise DownloadRefused("The file cannot be verified, so it cannot be saved.")
    folder = str(Path(data_dir).absolute() / DOWNLOADS_DIRNAME)
    return DownloadPlan(sanitize_pdf_name(filename), _PDF_TYPE, size, folder, payload_sha256)


def render_preview(plan: DownloadPlan) -> str:
    return (
        f"Save this file to Hearth?\nName: {plan.filename}\nType: PDF\nSize: {plan.size:,} bytes\n"
        f"Folder: {plan.folder}\nReply yes to save it, or no to skip."
    )


class DownloadApprovals:
    """In-memory one-use approvals, each bound to the exact plan it was issued for."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._open: dict[str, tuple[DownloadPlan, float]] = {}

    def issue(self, plan: DownloadPlan) -> str:
        token = secrets.token_urlsafe(16)
        self._open[token] = (plan, self._clock() + APPROVAL_TTL_SECONDS)
        return token

    def decline(self, token: str) -> None:
        self._open.pop(token, None)

    def consume(self, token: str, plan: DownloadPlan) -> bool:
        """Spend the token. A wrong plan or a late reply also spends it."""
        held = self._open.pop(str(token), None)
        return held is not None and held[0] is plan and self._clock() <= held[1]


def _close(handle: int | BinaryIO) -> None:
    with suppress(OSError):
        os.close(handle) if isinstance(handle, int) else handle.close()


@contextmanager
def _open_folder(path: Path, *, create: bool = False) -> Iterator[int]:
    if ".." in path.parts:
        raise DownloadRefused("The downloads folder path is invalid.")
    with ExitStack() as cleanup:
        try:
            fd = os.open(path.anchor, _DIRECTORY_FLAGS)
            cleanup.callback(_close, fd)
            for part in path.parts[1:]:
                try:
                    child_fd = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    with suppress(FileExistsError):
                        os.mkdir(part, 0o700, dir_fd=fd)
                    child_fd = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
                cleanup.callback(_close, child_fd)
                fd = child_fd
        except OSError as exc:
            raise DownloadRefused("The downloads folder could not be opened safely.") from exc
        yield fd


def _require_private_folder(folder_stat: os.stat_result) -> None:
    if stat.S_IMODE(folder_stat.st_mode) != 0o700 or folder_stat.st_uid != os.geteuid():
        raise DownloadRefused("The downloads folder must be private to Hearth to save this file.")


def _verify_destination(folder: Path, folder_fd: int) -> None:
    with _open_folder(folder) as current_fd:
        current = os.fstat(current_fd)
        if not os.path.samestat(os.fstat(folder_fd), current):
            raise DownloadRefused("The downloads folder changed, so nothing was saved.")
        _require_private_folder(current)


def _lstat(folder_fd: int, name: str) -> os.stat_result | None:
    with suppress(FileNotFoundError):
        return os.stat(name, dir_fd=folder_fd, follow_symlinks=False)
    return None


def _restore(folder_fd: int, hold: str, name: str) -> None:
    with suppress(OSError):  # no overwrite; on failure the entry stays under its hidden name
        os.link(hold, name, src_dir_fd=folder_fd, dst_dir_fd=folder_fd, follow_symlinks=False)
        os.unlink(hold, dir_fd=folder_fd)


def _claim(folder_fd: int, name: str, ours: os.stat_result) -> str | None:
    """Move our file at ``name`` to a secret name; anything else is left alone. OSError if the move fails."""
    found = _lstat(folder_fd, name)
    if found is None or not stat.S_ISREG(found.st_mode) or not os.path.samestat(found, ours):
        return None
    hold = f".discard-{secrets.token_hex(16)}.part"
    try:
        os.rename(name, hold, src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
    except FileNotFoundError:
        return None
    with suppress(OSError):
        if os.path.samestat(ours, os.stat(hold, dir_fd=folder_fd, follow_symlinks=False)):
            return hold
    _restore(folder_fd, hold, name)
    return None


def _remove_if_ours(folder_fd: int, name: str, ours: os.stat_result) -> bool:
    """True unless an entry of ours is still left at ``name`` or its hidden holding name."""
    hold = None
    try:
        hold = _claim(folder_fd, name, ours)
        hold is None or os.unlink(hold, dir_fd=folder_fd)
    except FileNotFoundError:
        pass
    except OSError:
        hold is None or _restore(folder_fd, hold, name)
        return False
    return True


def _verify_pdf(out: BinaryIO, plan: DownloadPlan, written: int) -> None:
    out.seek(0)
    if written != plan.size or hashlib.file_digest(out, "sha256").digest() != plan.payload_sha256:
        raise DownloadRefused("The file is not the PDF you approved, so nothing was saved.")
    out.seek(0)
    with suppress(PyPdfError, AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
        if len(PdfReader(out, strict=True).pages) > 0:
            return
    raise DownloadRefused("The file is not a readable PDF, so nothing was saved.")


def save_download(
    plan: DownloadPlan, approvals: DownloadApprovals, token: str, chunks: Iterable[bytes], *, data_dir: Path,
) -> Path:
    """Write the approved bytes once, under Hearth's trusted data directory."""
    if not approvals.consume(token, plan):
        raise DownloadRefused("There is no valid yes for this file, so nothing was saved.")
    validated = prepare_download_plan(data_dir, plan.filename, plan.content_type, plan.size,
                                      payload_sha256=plan.payload_sha256)
    if plan != validated:
        raise DownloadRefused("The file details do not match a safe Hearth download.")
    folder = Path(validated.folder)
    with _open_folder(folder, create=True) as folder_fd, ExitStack() as cleanup:
        _require_private_folder(os.fstat(folder_fd))
        temp_name = f".download-{secrets.token_hex(16)}.part"
        fd = os.open(temp_name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder_fd)
        cleanup.callback(_close, fd)
        identity, staged, out, published = None, temp_name, None, False
        try:
            identity = os.fstat(fd)
            out = os.fdopen(fd, "w+b", closefd=False)
            cleanup.callback(_close, out)
            written = 0
            for chunk in chunks:
                payload = memoryview(chunk).cast("B")
                written += len(payload)
                if written > validated.size:
                    raise DownloadRefused("The file is bigger than the size you approved, so nothing was saved.")
                out.write(payload)
            out.flush()
            _verify_pdf(out, validated, written)
            os.fsync(fd)
            _verify_destination(folder, folder_fd)
            staged = _claim(folder_fd, temp_name, identity) or ""  # link from a secret name checked to be ours
            if not staged:
                raise DownloadRefused("The temporary file changed, so nothing was saved.")
            try:
                os.link(staged, validated.filename, src_dir_fd=folder_fd, dst_dir_fd=folder_fd,
                        follow_symlinks=False)
            except FileExistsError:
                raise DownloadRefused(f"{validated.filename} is already saved, so nothing was changed.") from None
            published = True
            found = _lstat(folder_fd, validated.filename)
            if found is None or not os.path.samestat(found, identity):  # the link read a swapped name
                found is None or _remove_if_ours(folder_fd, validated.filename, found)
                raise DownloadRefused("The temporary file changed, so nothing was saved.")
            _verify_destination(folder, folder_fd)
            if not _remove_if_ours(folder_fd, staged, identity):
                raise DownloadRefused("The temporary file could not be removed, so nothing was saved.")
            return folder / validated.filename
        except BaseException:
            out is None or _close(out)
            with suppress(OSError):  # a name that survives a failed cleanup holds no bytes
                os.ftruncate(fd, 0)
            with suppress(OSError):  # one retry, so a passing lookup failure does not strand the staging file
                identity = identity or os.fstat(fd)
                for name in (staged, validated.filename) if published else (staged,):
                    _remove_if_ours(folder_fd, name, identity)
            raise
