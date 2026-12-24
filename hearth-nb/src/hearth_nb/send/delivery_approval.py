"""Single-use send delivery tokens tied to claimed approvals (HEA-53)."""

from __future__ import annotations

import contextvars
import hashlib
import os
import secrets
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hearth_nb.send.schema import SendRequest, parse_send_request

_SEND_TOKEN_TABLE = """
CREATE TABLE IF NOT EXISTS outbound_send_delivery_tokens (
    token TEXT PRIMARY KEY,
    approval_id TEXT NOT NULL UNIQUE,
    payload_hash TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
)
"""

_SEND_CLAIM_TABLE = """
CREATE TABLE IF NOT EXISTS outbound_send_delivery_claims (
    approval_id TEXT PRIMARY KEY,
    payload_hash TEXT NOT NULL,
    chat_id TEXT NOT NULL
)
"""

_LOCK = threading.RLock()
_HANDLES: dict[str, sqlite3.Connection] = {}


@dataclass(frozen=True)
class SendDeliveryMintScope:
    approval_id: str
    chat_id: str
    payload_hash: str


_MINT_SCOPE: contextvars.ContextVar[SendDeliveryMintScope | None] = contextvars.ContextVar(
    "hearth_nb_send_delivery_mint_scope",
    default=None,
)


def payload_hash_for_request(req: SendRequest, *, contact_draft: bool = False) -> str:
    recipient = req.recipient if contact_draft else req.recipient.lower()
    raw = f"{req.channel}\0{recipient}\0{req.text}\0{req.subject or ''}"
    if contact_draft:
        # Old contact draft approvals must be previewed again under the exact-address binding.
        raw = "contact-draft\0" + raw
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def payload_hash_for_tool_args(tool_args: dict[str, Any]) -> str:
    req = _parse_tool_args(tool_args)
    return payload_hash_for_request(req, contact_draft=bool(tool_args.get("contact_draft_name")))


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
        conn.execute(_SEND_CLAIM_TABLE)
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


def bind_send_delivery_mint_scope(scope: SendDeliveryMintScope) -> contextvars.Token[SendDeliveryMintScope | None]:
    """Set only from ApprovalGate immediately after an approval claim (never from tools)."""
    return _MINT_SCOPE.set(scope)


def reset_send_delivery_mint_scope(token: contextvars.Token[SendDeliveryMintScope | None]) -> None:
    _MINT_SCOPE.reset(token)


def _record_send_delivery_claim(*, approval_id: str, chat_id: str, payload_hash: str) -> bool:
    """Persist a claimed send approval binding; False when this approval_id was already claimed."""
    aid = str(approval_id or "").strip()
    if not aid:
        return False
    digest = str(payload_hash or "").strip()
    if not digest:
        return False
    with _LOCK:
        conn = _connection()
        cur = conn.execute(
            "INSERT OR IGNORE INTO outbound_send_delivery_claims "
            "(approval_id, payload_hash, chat_id) VALUES (?, ?, ?)",
            (aid, digest, str(chat_id)),
        )
        conn.commit()
        return cur.rowcount == 1


def mint_send_delivery_token_for_claimed_approval(tool_args: dict[str, Any]) -> str:
    """Mint a token only while a send mint scope is bound after user yes + claim."""
    scope = _MINT_SCOPE.get()
    if scope is None:
        raise PermissionError("send delivery tokens cannot be minted outside an approval claim")
    digest = payload_hash_for_tool_args(tool_args)
    if digest != scope.payload_hash:
        raise ValueError("send payload does not match the approved outbound message")
    aid = scope.approval_id
    with _LOCK:
        conn = _connection()
        existing = conn.execute(
            "SELECT 1 FROM outbound_send_delivery_tokens WHERE approval_id=?",
            (aid,),
        ).fetchone()
        if existing is not None:
            raise RuntimeError("send delivery token already minted for this approval")
        token = secrets.token_urlsafe(24)
        conn.execute(
            "INSERT INTO outbound_send_delivery_tokens (token, approval_id, payload_hash, used) "
            "VALUES (?, ?, ?, 0)",
            (token, aid, digest),
        )
        conn.commit()
    return token


def _approval_claim_allows_delivery(approval_id: str, payload_hash: str) -> bool:
    """True when the approval claim row exists with the same payload hash."""
    with _LOCK:
        conn = _connection()
        row = conn.execute(
            "SELECT payload_hash FROM outbound_send_delivery_claims WHERE approval_id=?",
            (str(approval_id),),
        ).fetchone()
    if row is None:
        return False
    return str(row[0]) == payload_hash


def _persisted_approval_allows_delivery(approval_id: str, payload_hash: str) -> bool:
    from hearth_nb.approvals_store import ApprovalStatus

    try:
        data_dir = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
        from hearth_nb.store.db import get_hearth_db

        handle = get_hearth_db(data_dir)
        raw = handle.conn.execute(
            "SELECT status, args_json FROM approvals WHERE id=?",
            (str(approval_id),),
        ).fetchone()
    except Exception:
        return False
    if raw is None:
        return False
    if str(raw[0]) not in {ApprovalStatus.APPROVED.value, ApprovalStatus.EXECUTED.value}:
        return False
    try:
        import json

        args = json.loads(str(raw[1]))
        if not isinstance(args, dict):
            return False
        expected = payload_hash_for_tool_args(args)
    except Exception:
        return False
    return expected == payload_hash


def consume_send_delivery_token(
    token: str | None, req: SendRequest, *, contact_draft: bool = False,
) -> bool:
    """Single-use: token must match a claimed approval and the request hash."""
    if not token or not str(token).strip():
        return False
    digest = payload_hash_for_request(req, contact_draft=contact_draft)
    with _LOCK:
        conn = _connection()
        row = conn.execute(
            "SELECT approval_id, payload_hash, used FROM outbound_send_delivery_tokens WHERE token=?",
            (str(token).strip(),),
        ).fetchone()
        if row is None or int(row[2]) != 0 or str(row[1]) != digest:
            return False
        approval_id = str(row[0])
        if not _approval_claim_allows_delivery(approval_id, digest):
            return False
        if persisted_approvals_enabled() and not _persisted_approval_allows_delivery(
            approval_id, digest
        ):
            return False
        cur = conn.execute(
            "UPDATE outbound_send_delivery_tokens SET used=1 WHERE token=? AND used=0",
            (str(token).strip(),),
        )
        conn.commit()
        return cur.rowcount == 1


def persisted_approvals_enabled() -> bool:
    from hearth_nb.approvals import PERSISTED_APPROVALS_FLAG
    import os

    return os.getenv(PERSISTED_APPROVALS_FLAG, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def reset_send_delivery_tokens_for_tests() -> None:
    with _LOCK:
        for conn in _HANDLES.values():
            with conn:
                conn.execute("DELETE FROM outbound_send_delivery_tokens")
                conn.execute("DELETE FROM outbound_send_delivery_claims")
        _HANDLES.clear()
    _MINT_SCOPE.set(None)
