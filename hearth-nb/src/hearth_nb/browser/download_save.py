"""HEA-418: prepare and save approved PDFs locally for later browser integration."""

from __future__ import annotations

import hashlib
import io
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


def _verify_destination(folder: Path, folder_fd: int, name: str, identity: os.stat_result) -> None:
    """Last step before success, with nothing after it: the path leads to our folder and holds our file."""
    try:
        with _open_folder(folder) as fresh:
            if not (os.path.samestat(os.fstat(fresh), os.fstat(folder_fd)) and _same_at(fresh, name, identity)):
                raise DownloadRefused("changed")
    except (DownloadRefused, OSError):
        raise DownloadRefused("The downloads folder changed, so nothing was saved.") from None
    _require_private_folder(os.fstat(folder_fd))


def _verify_pdf(body: bytes, plan: DownloadPlan) -> None:
    if len(body) != plan.size or hashlib.sha256(body).digest() != plan.payload_sha256:
        raise DownloadRefused("The file is not the PDF you approved, so nothing was saved.")
    with suppress(PyPdfError, AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
        if len(PdfReader(io.BytesIO(body), strict=True).pages) > 0:
            return
    raise DownloadRefused("The file is not a readable PDF, so nothing was saved.")


def _same_at(folder_fd: int, name: str, identity: os.stat_result) -> bool:
    return os.path.samestat(os.stat(name, dir_fd=folder_fd, follow_symlinks=False), identity)


def _retry(call, *args, **kwargs):
    for attempt in range(3):
        try:
            return call(*args, **kwargs)
        except FileNotFoundError:
            raise
        except OSError:
            if attempt == 2:
                raise


def _discard(name: str, folder_fd: int, ours: os.stat_result | None) -> bool:
    """Delete our inode at ``name`` (taken aside first); anything else is put back. True: none of ours is left."""
    if ours is None:
        return False
    aside = f".{secrets.token_hex(8)}.gone"
    try:
        _retry(os.rename, name, aside, src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    mine = None
    try:
        mine = os.path.samestat(os.stat(aside, dir_fd=folder_fd, follow_symlinks=False), ours)
        if mine:
            _retry(os.unlink, aside, dir_fd=folder_fd)
            return True
    except OSError:
        pass
    with suppress(OSError):  # put it back; a link never replaces, so a newer file at the name stays untouched
        os.link(aside, name, src_dir_fd=folder_fd, dst_dir_fd=folder_fd, follow_symlinks=False)
        os.unlink(aside, dir_fd=folder_fd)
    return mine is False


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
        _require_private_folder(os.fstat(folder_fd))
        body = bytearray()
        for chunk in chunks:  # the whole payload is checked in memory: the file only ever gets approved bytes
            body += memoryview(chunk).cast("B")
            if len(body) > validated.size:
                raise DownloadRefused("The file is bigger than the size you approved, so nothing was saved.")
        _verify_pdf(bytes(body), validated)
        tmp = f".{secrets.token_hex(8)}.part"  # private staging name: the approved name never holds partial bytes
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder_fd)
        identity = linked = None
        published = False
        try:
            identity = _retry(os.fstat, fd)
            view = memoryview(body)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
            try:  # a link never replaces an existing name
                os.link(tmp, name, src_dir_fd=folder_fd, dst_dir_fd=folder_fd, follow_symlinks=False)
            except FileExistsError:
                raise DownloadRefused(f"{name} is already saved, so nothing was changed.") from None
            published = True
            linked = _retry(os.stat, name, dir_fd=folder_fd, follow_symlinks=False)  # the entry our link made
            if not os.path.samestat(linked, identity):
                # only an entry our own link made (it matches the staging name) is ours to remove
                published = os.path.samestat(linked, os.stat(tmp, dir_fd=folder_fd, follow_symlinks=False))
                raise DownloadRefused("The file changed while it was saved, so nothing was saved.")
            _retry(os.unlink, tmp, dir_fd=folder_fd)  # the staging link is spent; nothing may follow the check below
            _verify_destination(folder, folder_fd, name, identity)
        except BaseException:
            emptied = False
            with suppress(OSError):  # the bytes go first, even if the removals below fail
                _retry(os.ftruncate, fd, 0)
                emptied = True
            gone = _discard(tmp, folder_fd, identity)
            if published:
                gone = _discard(name, folder_fd, linked or identity) and gone
            if not gone:
                state = "it is emptied" if emptied else "it may still hold part of the file"
                raise DownloadRefused(f"A leftover file in {folder} could not be removed ({state}).") from None
            raise
        else:
            return folder / name
        finally:
            _close(fd)
