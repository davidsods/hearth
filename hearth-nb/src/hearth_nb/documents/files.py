"""Temp download paths and optional keep-copies. Contents are not logged."""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

_KEY = re.compile(r"[^A-Za-z0-9_-]")


def safe_file_key(value: str) -> str:
    cleaned = _KEY.sub("", value or "")[:80]
    return cleaned or "document"


def make_download_dir(data_dir: Path) -> Path:
    root = Path(data_dir) / "inbound-tmp"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        root.chmod(0o700)
    except OSError:
        logger.warning("Document inbound-tmp chmod failed")
    tmp = Path(tempfile.mkdtemp(prefix="hearth-doc-", dir=root))
    try:
        tmp.chmod(0o700)
    except OSError:
        logger.warning("Document temp dir chmod failed")
    return tmp


def dispose_download(
    path: Path | None,
    *,
    keep: bool,
    data_dir: Path,
    file_key: str,
    filename: str,
) -> bool:
    """Delete the temp download. When keep is set, copy into the data dir first."""
    kept = False
    if path is not None and keep and path.is_file():
        try:
            suffix = Path(filename).suffix.lower()
            if suffix not in {".pdf", ".txt", ".md", ".markdown", ".docx"}:
                suffix = ""
            dest_dir = Path(data_dir) / "kept-documents"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / f"{safe_file_key(file_key)}{suffix}"
            partial = dest.with_name(dest.name + ".part")
            shutil.copyfile(path, partial)
            partial.replace(dest)
            kept = True
        except OSError:
            logger.warning("Document keep failed reason=keep_error")
            kept = False
    if path is not None:
        try:
            if path.is_file():
                path.unlink()
        except OSError:
            logger.warning("Document temp delete failed reason=temp_delete")
        parent = path.parent
        if parent.name.startswith("hearth-doc-"):
            shutil.rmtree(parent, ignore_errors=True)
    return kept