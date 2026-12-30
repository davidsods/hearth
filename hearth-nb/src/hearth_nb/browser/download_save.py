"""HEA-418: prepare and save approved PDFs locally for later browser integration."""

from __future__ import annotations

import ctypes
import hashlib
import io
import os
import re
import secrets
import stat
import sys
import tempfile
import time
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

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
        now = self._clock()
        for expired, (_, deadline) in self._open.copy().items():
            if deadline < now:
                self._open.pop(expired, None)
        token = secrets.token_urlsafe(16)
        self._open[token] = (plan, now + APPROVAL_TTL_SECONDS)
        return token

    def decline(self, token: str) -> None:
        self._open.pop(token, None)

    def consume(self, token: str, plan: DownloadPlan) -> bool:
        """Spend the token. A wrong plan or a late reply also spends it."""
        held = self._open.pop(str(token), None)
        return held is not None and held[0] is plan and self._clock() <= held[1]


def _close(handle: int) -> None:
    with suppress(OSError):
        os.close(handle)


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


def _require_current_folder(folder: Path, identity: os.stat_result) -> None:
    current = folder.lstat()
    if not os.path.samestat(current, identity):
        raise DownloadRefused("The downloads folder changed, so nothing was saved.")
    _require_private_folder(current)


@contextmanager
def _verify_destination(folder: Path, identity: os.stat_result) -> Iterator[int]:
    with ExitStack() as cleanup:
        try:
            fresh = cleanup.enter_context(_open_folder(folder))
            if not os.path.samestat(os.fstat(fresh), identity):
                raise DownloadRefused("The downloads folder moved.")
            _require_current_folder(folder, identity)
        except (DownloadRefused, OSError) as exc:
            raise DownloadRefused("The downloads folder changed, so nothing was saved.") from exc
        yield fresh


def _verify_pdf(body: bytes, plan: DownloadPlan) -> None:
    if len(body) != plan.size or hashlib.sha256(body).digest() != plan.payload_sha256:
        raise DownloadRefused("The file is not the PDF you approved, so nothing was saved.")
    with suppress(PyPdfError, AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
        if len(PdfReader(io.BytesIO(body), strict=True).pages) > 0:
            return
    raise DownloadRefused("The file is not a readable PDF, so nothing was saved.")


@contextmanager
def _stage(folder_fd: int) -> Iterator[int]:
    """Keep partial bytes off the directory tree, even when a write fails."""
    if sys.platform == "darwin":
        # macOS has no O_TMPFILE. TemporaryFile unlinks its empty scratch file
        # in the system temp directory before returning the open handle.
        scratch = tempfile.TemporaryFile()
        try:
            yield scratch.fileno()
        finally:
            with suppress(OSError):
                scratch.close()
    elif hasattr(os, "O_TMPFILE"):
        fd = os.open(".", os.O_RDWR | os.O_TMPFILE, 0o600, dir_fd=folder_fd)
        try:
            yield fd
        finally:
            _close(fd)
    else:
        raise DownloadRefused("This system cannot safely save the download.")


def _publish(fd: int, folder: Path, folder_fd: int, name: str) -> None:
    """Commit the verified descriptor atomically, with no replacement or rollback."""
    _require_current_folder(folder, os.fstat(folder_fd))
    if sys.platform == "darwin":
        clone = ctypes.CDLL(None, use_errno=True).fclonefileat
        clone.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
        clone.restype = ctypes.c_int
        if clone(fd, folder_fd, os.fsencode(name), 0):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), name)
    else:
        # Linux permits linking a publishable O_TMPFILE inode through procfs.
        os.link(f"/proc/self/fd/{fd}", name, dst_dir_fd=folder_fd, follow_symlinks=True)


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
    name = validated.filename
    with _open_folder(folder, create=True) as folder_fd:
        folder_identity = os.fstat(folder_fd)
        _require_private_folder(folder_identity)
        body = bytearray()
        for chunk in chunks:
            with memoryview(chunk).cast("B") as view:
                if len(view) > validated.size - len(body):
                    raise DownloadRefused("The file is bigger than the size you approved, so nothing was saved.")
                body += view
        _verify_pdf(bytes(body), validated)
        with _stage(folder_fd) as fd:
            staged = os.fstat(fd)
            if staged.st_nlink != 0:
                raise DownloadRefused("The temporary file could not be secured, so nothing was saved.")
            os.fchmod(fd, 0o600)
            view = memoryview(body)
            while view:
                written = os.write(fd, view)
                if not written:
                    raise OSError("The download write made no progress.")
                view = view[written:]
            os.fsync(fd)
            if hashlib.sha256(os.pread(fd, validated.size + 1, 0)).digest() != validated.payload_sha256:
                raise DownloadRefused("The file changed while it was saved, so nothing was saved.")
            with _verify_destination(folder, folder_identity) as fresh:
                try:
                    _publish(fd, folder, fresh, name)
                except FileExistsError:
                    raise DownloadRefused(f"{name} is already saved, so nothing was changed.") from None
            try:
                with _verify_destination(folder, folder_identity) as fresh, ExitStack() as cleanup:
                    saved_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fresh)
                    cleanup.callback(_close, saved_fd)
                    saved = os.fstat(saved_fd)
                    if not stat.S_ISREG(saved.st_mode) or saved.st_size != validated.size:
                        raise DownloadRefused("The saved file changed.")
                    # APFS cloning creates a new inode, so verify its bytes.
                    if sys.platform == "darwin":
                        if hashlib.sha256(os.pread(saved_fd, validated.size + 1, 0)).digest() != validated.payload_sha256:
                            raise DownloadRefused("The saved file changed.")
                    elif not os.path.samestat(saved, staged):
                        raise DownloadRefused("The saved file changed.")
                    if not os.path.samestat(os.stat(name, dir_fd=fresh, follow_symlinks=False), saved):
                        raise DownloadRefused("The saved file moved.")
                    _require_current_folder(folder, folder_identity)
            except (DownloadRefused, OSError) as exc:
                raise DownloadRefused("Hearth could not confirm the PDF at the approved path.") from exc
    return folder / name
