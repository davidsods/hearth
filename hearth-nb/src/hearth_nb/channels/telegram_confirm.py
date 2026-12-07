"""Telegram inline confirm buttons for nb approval prompts (HEA-103)."""

from __future__ import annotations

import os
import secrets
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import re
from typing import Any, Literal

from hearth_nb.approvals import APPROVAL_PENDING_TTL_SEC, ApprovalGate, PendingAction

HEARTH_NB_CONFIRM_BUTTONS_ENABLED_ENV = "HEARTH_NB_CONFIRM_BUTTONS_ENABLED"

_HEARTH_CB_PREFIX = "hearth-cb:\x1f"
_PAYLOAD_META_KEYS = frozenset({"impact", "summary", "_hearth_chat_id"})
_TRIVIAL_MODEL_APPROVAL_REPLIES = frozenset(
    {"yes", "y", "ok", "okay", "sure", "yep", "yeah", "approve", "confirm", "no", "n", "cancel"}
)


def confirm_buttons_enabled_from_env() -> bool:
    raw = os.environ.get(HEARTH_NB_CONFIRM_BUTTONS_ENABLED_ENV)
    if raw is None or not str(raw).strip():
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def encode_confirm_button(*, label: str, token: str) -> str:
    return f"{_HEARTH_CB_PREFIX}{token}\x1f{label}"


def _format_arg_value(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    return str(value).strip()


def format_pending_tool_args(payload: dict[str, Any]) -> str:
    """Human-readable gated tool args for prompts and button labels (HEA-224)."""
    parts: list[str] = []
    for key in sorted(payload):
        if key in _PAYLOAD_META_KEYS:
            continue
        val = payload[key]
        if val is None or val == "":
            continue
        parts.append(f"{key}={_format_arg_value(val)}")
    return ", ".join(parts)


def build_deterministic_approval_prompt(gate: ApprovalGate, chat_id: str) -> str | None:
    pending = gate.get_pending(chat_id)
    if pending is None:
        return None
    args_text = format_pending_tool_args(pending.payload)
    detail = args_text if args_text else pending.summary
    return (
        f"I need your approval before I run **{pending.action_type}** ({pending.impact.value}):\n"
        f"{detail}\n\n"
        "Reply **yes** to proceed, or **no** to cancel."
    )


def deterministic_confirm_button_labels(pending: PendingAction) -> tuple[str, str]:
    args_text = format_pending_tool_args(pending.payload)
    if args_text:
        yes_label = f"Yes — {pending.action_type} ({args_text})"
    else:
        yes_label = f"Yes — {pending.action_type}"
    return yes_label, "No — cancel"


def is_trivial_model_approval_reply(text: str) -> bool:
    t = re.sub(r"\*+", "", (text or "").strip().lower())
    t = t.rstrip(".!? ")
    return t in _TRIVIAL_MODEL_APPROVAL_REPLIES


def merge_deterministic_approval_reply(
    model_reply: str | None, gate: ApprovalGate, chat_id: str
) -> str:
    prompt = build_deterministic_approval_prompt(gate, chat_id)
    if prompt is None:
        return model_reply or ""
    extra = (model_reply or "").strip()
    if extra and not is_trivial_model_approval_reply(extra):
        return f"{prompt}\n\n{extra}"
    return prompt


def decode_confirm_button(cell: str) -> tuple[str, str] | None:
    if not cell.startswith(_HEARTH_CB_PREFIX):
        return None
    rest = cell[len(_HEARTH_CB_PREFIX) :]
    token, sep, label = rest.partition("\x1f")
    if sep != "\x1f" or not token or not label:
        return None
    return token, label


CallbackChoice = Literal["approve", "deny"]


@dataclass(frozen=True)
class ConfirmButtonIssue:
    buttons: list[list[str]]
    yes_token: str
    no_token: str


class ApprovalCallbackStore:
    """Opaque callback tokens bound to chat, user, and approve/deny choice."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self._conn = sqlite3.connect(
            ":memory:" if db_path is None else str(db_path), check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS approval_callbacks ("
                "token TEXT PRIMARY KEY, chat_id TEXT NOT NULL, user_id TEXT NOT NULL, "
                "choice TEXT NOT NULL, created_at TEXT NOT NULL, used_at TEXT)"
            )
            self._conn.commit()

    def clear_chat(self, chat_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM approval_callbacks WHERE chat_id=?", (str(chat_id),))
            self._conn.commit()

    def issue_pair(
        self,
        chat_id: str,
        user_id: str,
        *,
        yes_label: str,
        no_label: str,
    ) -> ConfirmButtonIssue:
        self.clear_chat(chat_id)
        yes_token = secrets.token_urlsafe(16)
        no_token = secrets.token_urlsafe(16)
        ts = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        with self._lock:
            for token, choice in ((yes_token, "approve"), (no_token, "deny")):
                self._conn.execute(
                    "INSERT INTO approval_callbacks VALUES (?,?,?,?,?,NULL)",
                    (token, str(chat_id), str(user_id), choice, ts),
                )
            self._conn.commit()
        row = [
            [
                encode_confirm_button(label=yes_label, token=yes_token),
                encode_confirm_button(label=no_label, token=no_token),
            ]
        ]
        return ConfirmButtonIssue(buttons=row, yes_token=yes_token, no_token=no_token)

    def known_token(self, token: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM approval_callbacks WHERE token=?", (str(token),)
            ).fetchone()
        return row is not None

    def consume(
        self,
        token: str,
        *,
        chat_id: str,
        user_id: str,
        gate: ApprovalGate,
    ) -> CallbackChoice | None:
        if not token or not gate.has_pending(chat_id):
            return None
        if gate.pending_expired(chat_id):
            gate.clear(chat_id)
            self.clear_chat(chat_id)
            return None
        now = datetime.now(timezone.utc)
        with self._lock:
            row = self._conn.execute(
                "SELECT chat_id,user_id,choice,created_at,used_at FROM approval_callbacks WHERE token=?",
                (str(token),),
            ).fetchone()
            if row is None:
                return None
            if str(row["chat_id"]) != str(chat_id) or str(row["user_id"]) != str(user_id):
                return None
            if row["used_at"] is not None:
                return None
            created = datetime.fromisoformat(str(row["created_at"]))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if now - created > timedelta(seconds=APPROVAL_PENDING_TTL_SEC):
                return None
            choice = str(row["choice"])
            if choice not in {"approve", "deny"}:
                return None
            used = now.replace(microsecond=0).isoformat()
            self._conn.execute(
                "UPDATE approval_callbacks SET used_at=? WHERE token=?", (used, str(token))
            )
            self._conn.execute(
                "UPDATE approval_callbacks SET used_at=? WHERE chat_id=? AND used_at IS NULL",
                (used, str(chat_id)),
            )
            self._conn.commit()
        return "approve" if choice == "approve" else "deny"


_CALLBACK_BY_DB: dict[str, ApprovalCallbackStore] = {}


def callback_store_for_gate(gate: ApprovalGate) -> ApprovalCallbackStore:
    memory = gate._memory  # noqa: SLF001 — per approvals.db file
    db_name = str(getattr(memory._conn, "database", "") or "")
    key = db_name if db_name and db_name != ":memory:" else str(id(memory))
    if key not in _CALLBACK_BY_DB:
        path: Path | str | None = db_name if db_name and db_name != ":memory:" else None
        _CALLBACK_BY_DB[key] = ApprovalCallbackStore(path)
    return _CALLBACK_BY_DB[key]


def issue_confirm_buttons(gate: ApprovalGate, chat_id: str, user_id: str) -> list[list[str]]:
    if gate.pending_expired(chat_id):
        return []
    pending = gate.get_pending(chat_id)
    if pending is None:
        return []
    yes_label, no_label = deterministic_confirm_button_labels(pending)
    issue = callback_store_for_gate(gate).issue_pair(
        chat_id, user_id, yes_label=yes_label, no_label=no_label
    )
    return issue.buttons