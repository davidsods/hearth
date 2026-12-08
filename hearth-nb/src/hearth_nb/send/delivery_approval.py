"""Single-use send delivery tokens tied to claimed approvals (HEA-53)."""

from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
import threading
from pathlib import Path
from typing import Any

from hearth_nb.send.schema import SendRequest, parse_send_request

_SEND_TOKEN_TABLE = """
CREATE TABLE IF NOT EXISTS outbound_send_delivery_tokens (
    token TEXT PRIMARY KEY,
    approval_id TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
)
"""

_LOCK = threading.RLock()
_HANDLES: dict[str, sqlite3.Connection] = {}


def payload_hash_for_request(req: SendRequest) -> str:
    raw = f"{req.channel}\0{req.recipient.lower()}\0{req.text}\0{req.subject or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _tokens_db_path() -> Path:
    data = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
    return data / "nb" / "outbound-send-tokens.db"


def _connection() -> sqlite3.Connection:
    path = _tokens_db_path()
    key = str(path.expanduser().resolve())
    with _LOCK:
        existing = _HANDLES.get(key)
        if existing is not None:
            return existing
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), check_same_thread=False, timeout=5.0)
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute(_SEND_TOKEN_TABLE)
        conn.commit()
        _HANDLES[key] = conn
        return conn


def _parse_tool_args(tool_args: dict[str, Any]) -> SendRequest:
    return parse_send_request(
        recipient=tool_args.get("recipient", ""),
        channel=tool_args.get("channel", ""),
        text=tool_args.get("text", ""),
        subject=tool_args.get("subject"),
        body=tool_args.get("body"),
    )


def issue_send_delivery_token_for_tool_args(
    tool_args: dict[str, Any],
    *,
    approval_id: str,
) -> str:
    """Mint a delivery token after an approval claim; bound to the outbound payload hash."""
    req = _parse_tool_args(tool_args)
    digest = payload_hash_for_request(req)
    token = secrets.token_urlsafe(24)
    aid = str(approval_id or "").strip() or secrets.token_hex(8)
    with _LOCK:
        conn = _connection()
        conn.execute(
            "INSERT INTO outbound_send_delivery_tokens (token, approval_id, payload_hash, used) "
            "VALUES (?, ?, ?, 0)",
            (token, aid, digest),
        )
        conn.commit()
    return token


def consume_send_delivery_token(token: str | None, req: SendRequest) -> bool:
    """Single-use: token must match the request hash and must not have been spent."""
    if not token or not str(token).strip():
        return False
    digest = payload_hash_for_request(req)
    with _LOCK:
        conn = _connection()
        row = conn.execute(
            "SELECT payload_hash, used FROM outbound_send_delivery_tokens WHERE token=?",
            (str(token).strip(),),
        ).fetchone()
        if row is None or int(row[1]) != 0 or str(row[0]) != digest:
            return False
        cur = conn.execute(
            "UPDATE outbound_send_delivery_tokens SET used=1 WHERE token=? AND used=0",
            (str(token).strip(),),
        )
        conn.commit()
        return cur.rowcount == 1


def reset_send_delivery_tokens_for_tests() -> None:
    with _LOCK:
        for conn in _HANDLES.values():
            with conn:
                conn.execute("DELETE FROM outbound_send_delivery_tokens")
        _HANDLES.clear()