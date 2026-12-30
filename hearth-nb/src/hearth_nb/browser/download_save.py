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


def downloads_folder(data_dir: Path) -> Path:
    return Path(data_dir).absolute() / DOWNLOADS_DIRNAME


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
    return DownloadPlan(sanitize_pdf_name(filename), _PDF_TYPE, size, str(downloads_folder(data_dir)), payload_sha256)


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
    """Close quietly: a close error after publication must not turn a finished save into a failure."""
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


def _remove_if_ours(folder_fd: int, name: str, *ours: os.stat_result | None, force: bool = False) -> bool:
    """Remove ``name`` only if it is one of ``ours``, checked after renaming it aside so check and unlink hit
    the same object; anything else is renamed back untouched. True once nothing of ours is left there."""
    hold = f".discard-{secrets.token_hex(16)}.part"
    try:
        os.rename(name, hold, src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        found = _lstat(folder_fd, hold)
        removed = found is None or force or any(s is not None and os.path.samestat(s, found) for s in ours)
        if removed:
            os.unlink(hold, dir_fd=folder_fd)
    except FileNotFoundError:
        removed = True
    except OSError:
        removed = False
    if not removed and _lstat(folder_fd, name) is None:  # put it back only if the name is still free
        with suppress(OSError):
            os.rename(hold, name, src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
    return removed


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
        identity: os.stat_result | None = None
        published: os.stat_result | None = None
        out, linked = None, False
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
            staged = _lstat(folder_fd, temp_name)
            if staged is None or not os.path.samestat(identity, staged):
                raise DownloadRefused("The temporary file changed, so nothing was saved.")
            try:
                os.link(temp_name, validated.filename, src_dir_fd=folder_fd, dst_dir_fd=folder_fd,
                        follow_symlinks=False)
            except FileExistsError:
                raise DownloadRefused(f"{validated.filename} is already saved, so nothing was changed.") from None
            linked = True
            # Record only entries our link can have made; a later unrelated replacement is never ours.
            found, staged = _lstat(folder_fd, validated.filename), _lstat(folder_fd, temp_name)
            if found is not None and any(s is not None and os.path.samestat(found, s) for s in (identity, staged)):
                published = found
            _verify_destination(folder, folder_fd)
            if published is None or not os.path.samestat(published, identity):
                raise DownloadRefused("The saved file changed before the save finished.")
            if not _remove_if_ours(folder_fd, temp_name, identity):
                raise DownloadRefused("The temporary file could not be removed, so nothing was saved.")
            return folder / validated.filename
        except BaseException:
            # Undo only what we created: drop buffered bytes, then empty the file so none survive a failed unlink.
            if out is not None:
                _close(out)
            with suppress(OSError):
                os.ftruncate(fd, 0)
            if identity is None:  # fstat failed: the random O_EXCL name is ours
                _remove_if_ours(folder_fd, temp_name, None, force=True)
            for name in (temp_name, validated.filename) if linked else (temp_name,):
                _remove_if_ours(folder_fd, name, identity, published)
            raise
