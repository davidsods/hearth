"""Handoff-token auth for egress permit IPC (HEA-242; stdlib only)."""

from __future__ import annotations

import os
import secrets
import threading
from pathlib import Path

_TOKEN_FILE_NAME = "egress-permit-handoff.token"
HANDOFF_TOKEN_ENV = "HEARTH_NB_EGRESS_PERMIT_HANDOFF_TOKEN"

_lock = threading.Lock()
_handoff_secret: str | None = None


def handoff_token_path() -> Path | None:
    data = os.environ.get("HEARTH_DATA_DIR", "").strip()
    if not data:
        return None
    return Path(data).expanduser() / _TOKEN_FILE_NAME


def install_handoff_secret(token: str | None = None) -> str:
    """Generate (or set) the proxy handoff secret and write a one-time launcher file."""
    value = token or secrets.token_hex(32)
    with _lock:
        global _handoff_secret
        _handoff_secret = value
    path = handoff_token_path()
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding="utf-8")
        os.chmod(path, 0o600)
    return value


def handoff_secret() -> str | None:
    with _lock:
        return _handoff_secret


def verify_handoff_token(token: str) -> bool:
    expected = handoff_secret()
    if not expected or not token:
        return False
    return secrets.compare_digest(str(token).strip(), expected)


def read_launch_handoff_token() -> str:
    """Token for the pre-sandbox launcher (env first, else one-time data-dir file)."""
    raw = os.environ.get(HANDOFF_TOKEN_ENV, "").strip()
    if raw:
        return raw
    path = handoff_token_path()
    if path is None or not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def consume_launch_handoff_token_file() -> None:
    path = handoff_token_path()
    if path is None:
        return
    try:
        path.unlink()
    except FileNotFoundError:
        pass