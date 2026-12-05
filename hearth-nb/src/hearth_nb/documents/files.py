"""Temp download paths (``hearth_daemon.documents.files`` subset)."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

_KEY = re.compile(r"[^A-Za-z0-9_-]")


def safe_file_key(value: str) -> str:
    cleaned = _KEY.sub("", value or "")[:80]
    return cleaned or "document"


def make_download_dir(data_dir: Path) -> Path:
    root = Path(data_dir) / "inbound-tmp"
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="hearth-doc-", dir=root))