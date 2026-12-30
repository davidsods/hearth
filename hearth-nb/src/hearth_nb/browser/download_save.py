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


def _verify_pdf(out: BinaryIO, plan: DownloadPlan, written: int) -> None:
    out.seek(0)
    if written != plan.size or hashlib.file_digest(out, "sha256").digest() != plan.payload_sha256:
        raise DownloadRefused("The file is not the PDF you approved, so nothing was saved.")
    out.seek(0)
    with suppress(PyPdfError, AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
        if len(PdfReader(out, strict=True).pages) > 0:
            return
    raise DownloadRefused("The file is not a readable PDF, so nothing was saved.")


def _discard(name: str, folder_fd: int, identity: os.stat_result | None) -> bool:
    """Remove ``name`` only if it is the file ``identity``. It is first moved to a private name,
    so a replacement can never be unlinked between the check and the removal."""
    held = f".{secrets.token_hex(16)}.part"
    try:
        os.rename(name, held, src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        if identity and not os.path.samestat(os.stat(held, dir_fd=folder_fd, follow_symlinks=False), identity):
            os.link(held, name, src_dir_fd=folder_fd, dst_dir_fd=folder_fd)  # not ours: put it back
    except OSError:
        return True  # unreadable or the name is taken again: leave it, never delete what is not ours
    for _ in range(3):
        try:
            os.unlink(held, dir_fd=folder_fd)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            continue
    return False


def _linked(folder_fd: int, name: str, stage: str, identity: os.stat_result) -> os.stat_result:
    """What ``os.link`` published: our file, or whatever sat under the staging name at that moment."""
    try:
        final = os.stat(name, dir_fd=folder_fd, follow_symlinks=False)
        for candidate in (identity, os.stat(stage, dir_fd=folder_fd, follow_symlinks=False)):
            if os.path.samestat(final, candidate):
                return candidate
    except OSError:
        pass
    return identity


def _verify_published(folder: Path, folder_fd: int, name: str, identity: os.stat_result) -> None:
    _verify_destination(folder, folder_fd)
    if not os.path.samestat(os.stat(name, dir_fd=folder_fd, follow_symlinks=False), identity):
        raise DownloadRefused("The saved file changed, so nothing was saved.")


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
        name, stage, published, created, fd, clean = (
            validated.filename, f".{secrets.token_hex(16)}.part", False, False, None, True)
        identity = out = None
        try:  # bytes live under a private random name; the final name appears only once verified
            fd = os.open(stage, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder_fd)
            created = True  # only now is the staging name ours to remove
            cleanup.callback(_close, fd)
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
            try:  # link never overwrites and is atomic: the name only ever shows complete, verified bytes
                os.link(stage, name, src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
            except FileExistsError:
                raise DownloadRefused(f"{name} is already saved, so nothing was changed.") from None
            published = True  # from here any failure removes the final name again
            if not _discard(stage, folder_fd, identity):
                raise DownloadRefused("The save could not be finished cleanly, so nothing was saved.")
            _verify_published(folder, folder_fd, name, identity)  # last, so a late folder swap is caught
            return folder / name
        except BaseException:
            if published:
                clean = _discard(name, folder_fd, _linked(folder_fd, name, stage, identity))
            if out is not None:
                _close(out)  # flush buffered bytes now so the truncation below is final
            if fd is not None:
                with suppress(OSError):  # a failed removal below must not leave bytes behind
                    os.ftruncate(fd, 0)
            raise
        finally:
            if created:
                clean = _discard(stage, folder_fd, identity) and clean
            if not clean:
                raise DownloadRefused(f"Some leftover files in {folder} could not be removed (they are emptied).")
