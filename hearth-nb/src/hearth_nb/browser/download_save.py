"""HEA-418: save one approved PDF into the private Hearth downloads folder.

Local building blocks for a later browser approval slice. Nothing here touches
the browser, and preparing or declining a plan never creates a folder or file.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024
APPROVAL_TTL_SECONDS = 600
DOWNLOADS_DIRNAME = "downloads"
_PDF_TYPE = "application/pdf"
_PDF_MAGIC = b"%PDF-"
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

    def digest(self) -> str:
        body = json.dumps([self.filename, self.content_type, self.size, self.folder])
        return hashlib.sha256(body.encode()).hexdigest()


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


def prepare_download_plan(data_dir: Path, filename: str, content_type: str, size: int) -> DownloadPlan:
    """Validate the offer and describe it. Pure: no folder or file is created."""
    if str(content_type or "").split(";", 1)[0].strip().lower() != _PDF_TYPE:
        raise DownloadRefused("Only PDF files can be saved.")
    if type(size) is not int or size <= 0:
        raise DownloadRefused("The file size is unknown, so it cannot be saved.")
    if size > MAX_DOWNLOAD_BYTES:
        raise DownloadRefused(f"That file is larger than the {MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB limit.")
    return DownloadPlan(sanitize_pdf_name(filename), _PDF_TYPE, size, str(downloads_folder(data_dir)))


def render_preview(plan: DownloadPlan) -> str:
    return (
        "Save this file to Hearth?\n"
        f"Name: {plan.filename}\nType: PDF\nSize: {plan.size:,} bytes\nFolder: {plan.folder}\n"
        "Reply yes to save it, or no to skip."
    )


class DownloadApprovals:
    """In-memory one-use approvals, each bound to the exact plan it was issued for."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._open: dict[str, tuple[str, float]] = {}

    def issue(self, plan: DownloadPlan) -> str:
        token = secrets.token_urlsafe(16)
        self._open[token] = (plan.digest(), self._clock() + APPROVAL_TTL_SECONDS)
        return token

    def decline(self, token: str) -> None:
        self._open.pop(token, None)

    def consume(self, token: str, plan: DownloadPlan) -> bool:
        """Spend the token. A wrong plan or a late reply also spends it."""
        held = self._open.pop(str(token), None)
        return held is not None and held[0] == plan.digest() and self._clock() <= held[1]


@contextmanager
def _open_folder(path: Path, *, create: bool = False) -> Iterator[int]:
    if ".." in path.parts:
        raise DownloadRefused("The downloads folder path is invalid.")
    with ExitStack() as cleanup:
        try:
            fd = os.open(path.anchor, _DIRECTORY_FLAGS)
            cleanup.callback(os.close, fd)
            for part in path.parts[1:]:
                try:
                    child_fd = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    with suppress(FileExistsError):
                        os.mkdir(part, 0o700, dir_fd=fd)
                    child_fd = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
                cleanup.callback(os.close, child_fd)
                fd = child_fd
        except OSError as exc:
            raise DownloadRefused("The downloads folder could not be opened safely.") from exc
        yield fd


def save_download(
    plan: DownloadPlan, approvals: DownloadApprovals, token: str, chunks: Iterable[bytes], *, data_dir: Path,
) -> Path:
    """Write the approved bytes once, under Hearth's trusted data directory."""
    if not approvals.consume(token, plan):
        raise DownloadRefused("There is no valid yes for this file, so nothing was saved.")
    validated = prepare_download_plan(data_dir, plan.filename, plan.content_type, plan.size)
    if plan != validated:
        raise DownloadRefused("The file details do not match a safe Hearth download.")

    folder = Path(validated.folder)
    with _open_folder(folder, create=True) as folder_fd:
        os.fchmod(folder_fd, 0o700)
        temp_name = f".download-{secrets.token_hex(16)}.part"
        fd = os.open(temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder_fd)
        try:
            written, head = 0, b""
            with os.fdopen(fd, "wb") as out:
                for chunk in chunks:
                    payload = memoryview(chunk).cast("B")
                    written += len(payload)
                    if written > validated.size:
                        raise DownloadRefused("The file is bigger than the size you approved, so nothing was saved.")
                    head += payload[: len(_PDF_MAGIC) - len(head)]
                    out.write(payload)
                out.flush()
                os.fsync(out.fileno())
            if written != validated.size or head != _PDF_MAGIC:
                raise DownloadRefused("The file is not the PDF you approved, so nothing was saved.")

            # The returned path must still name the directory opened for this save.
            with _open_folder(folder) as current_fd:
                if not os.path.samestat(os.fstat(folder_fd), os.fstat(current_fd)):
                    raise DownloadRefused("The downloads folder changed, so nothing was saved.")
            try:
                os.link(temp_name, validated.filename, src_dir_fd=folder_fd, dst_dir_fd=folder_fd,
                        follow_symlinks=False)
            except FileExistsError:
                raise DownloadRefused(f"{validated.filename} is already saved, so nothing was changed.") from None
            return folder / validated.filename
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temp_name, dir_fd=folder_fd)
