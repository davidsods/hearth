"""Stale permit-file cleanup (legacy); dynamic permits use proxy IPC only (HEA-242)."""

from __future__ import annotations

import os
from pathlib import Path

_PERMITS_BASENAME = "egress-proxy-permits.json"


def legacy_permits_file_in_data_dir() -> Path | None:
    data = os.environ.get("HEARTH_DATA_DIR", "").strip()
    if not data:
        return None
    return Path(data).expanduser() / _PERMITS_BASENAME


def remove_legacy_permits_file() -> None:
    path = legacy_permits_file_in_data_dir()
    if path is not None and path.is_file():
        path.unlink(missing_ok=True)