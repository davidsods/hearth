"""Confirmation gate (ported from ``hearth_daemon.approvals``; sqlite store, no hearth-daemon dep)."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable


class ImpactTag(str, Enum):
    DESTRUCTIVE, OUTBOUND, SPEND, BEHAVIOR = "destructive", "outbound", "spend", "behavior"


YES_PATTERNS = re.compile(
    r"^\s*(y|yes|yeah|yep|approve|confirm|ok|okay|do\s+it|go\s+ahead|please\s+send)\s*[.!?]?\s*$",
    re.I,
)
NO_PATTERNS = re.compile(
    r"^\s*(n|no|nope|cancel|deny|stop|don't|do\s+not|never\s+mind|nevermind)\s*[.!?]?\s*$",
    re.I,
)

APPROVAL_PENDING_TTL_SEC = 600


def parse_confirmation(text: str) -> bool | None:
    t = text.strip()
    if YES_PATTERNS.match(t):
        return True
    if NO_PATTERNS.match(t):
        return False
    return None


@dataclass(frozen=True)
class PendingAction:
    action_type: str
    impact: ImpactTag
    summary: str
    payload: dict[str, Any]


ActionExecutor = Callable[[dict[str, Any]], str]


class PendingApprovalStore:
    def __init__(self, db_path: Path | str | None = None) -> None:
        self._conn = sqlite3.connect(
            ":memory:" if db_path is None else str(db_path), check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS pending_approvals ("
                "chat_id TEXT PRIMARY KEY, action_type TEXT, payload_json TEXT, created_at TEXT)"
            )

    def save_pending_approval(self, chat_id: str, action_type: str, payload: dict[str, Any]) -> None:
        ts = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        with self._lock:
            self._conn.execute(
                "INSERT INTO pending_approvals VALUES (?,?,?,?) "
                "ON CONFLICT(chat_id) DO UPDATE SET action_type=excluded.action_type,"
                "payload_json=excluded.payload_json, created_at=excluded.created_at",
                (str(chat_id), action_type, json.dumps(payload), ts),
            )
            self._conn.commit()

    def get_pending_approval(self, chat_id: str) -> tuple[str, dict[str, Any]] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT action_type,payload_json,created_at FROM pending_approvals WHERE chat_id=?",
                (str(chat_id),),
            ).fetchone()
        if not row:
            return None
        payload = json.loads(str(row["payload_json"]))
        return (str(row["action_type"]), payload) if isinstance(payload, dict) else None

    def pending_created_at(self, chat_id: str) -> datetime | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT created_at FROM pending_approvals WHERE chat_id=?",
                (str(chat_id),),
            ).fetchone()
        if not row:
            return None
        created = datetime.fromisoformat(str(row["created_at"]))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return created

    def clear_pending_approval(self, chat_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM pending_approvals WHERE chat_id=?", (str(chat_id),))
            self._conn.commit()


class ApprovalGate:
    def __init__(self, memory: PendingApprovalStore) -> None:
        self._memory = memory
        self._executors: dict[str, ActionExecutor] = {}

    def register_executor(self, action_type: str, executor: ActionExecutor) -> None:
        self._executors[action_type] = executor

    def has_pending(self, chat_id: str) -> bool:
        if self.pending_expired(chat_id):
            self.clear(chat_id)
            return False
        return self._memory.get_pending_approval(chat_id) is not None

    def pending_expired(self, chat_id: str) -> bool:
        created = self._memory.pending_created_at(chat_id)
        if created is None:
            return False
        age = datetime.now(timezone.utc) - created
        return age > timedelta(seconds=APPROVAL_PENDING_TTL_SEC)

    def get_pending(self, chat_id: str) -> PendingAction | None:
        raw = self._memory.get_pending_approval(chat_id)
        if raw is None:
            return None
        action_type, payload = raw
        try:
            impact = ImpactTag(str(payload.get("impact", ImpactTag.OUTBOUND.value)))
        except ValueError:
            impact = ImpactTag.OUTBOUND
        return PendingAction(action_type, impact, str(payload.get("summary", action_type)), payload)

    def request(
        self,
        chat_id: str,
        *,
        action_type: str,
        impact: ImpactTag,
        summary: str,
        payload: dict[str, Any] | None = None,
    ) -> str:
        body = dict(payload or {})
        body["impact"], body["summary"] = impact.value, summary
        self._memory.save_pending_approval(chat_id, action_type, body)
        return (
            f"I need your approval before I do this ({impact.value}):\n{summary}\n\n"
            "Reply **yes** to proceed, or **no** to cancel."
        )

    def execute_approved(self, chat_id: str) -> str:
        pending = self.get_pending(chat_id)
        if pending is None:
            raise RuntimeError("No pending approval to execute")
        ex = self._executors.get(pending.action_type)
        if ex is None:
            self.clear(chat_id)
            raise RuntimeError(f"No executor for {pending.action_type!r}")
        try:
            return ex(pending.payload)
        finally:
            self.clear(chat_id)

    def clear(self, chat_id: str) -> None:
        self._memory.clear_pending_approval(chat_id)

    def handle_user_reply(self, chat_id: str, text: str) -> str | None:
        if self.pending_expired(chat_id):
            self.clear(chat_id)
            return "That approval request expired — ask me again if you still want to do it."
        pending = self.get_pending(chat_id)
        if pending is None:
            return None
        d = parse_confirmation(text)
        if d is True:
            return self.execute_approved(chat_id)
        if d is False:
            self.clear(chat_id)
            from hearth_nb.approval_outcome_reply import (
                approval_denied_reply_for_action,
                denied_reply_enabled,
            )

            if denied_reply_enabled():
                return approval_denied_reply_for_action(pending.action_type)
            return f"Cancelled. I did **not** run: {pending.summary}"
        return (
            f"I still need an explicit yes or no before I ({pending.impact.value}): "
            f"{pending.summary}\n\nReply **yes** to proceed, or **no** to cancel."
        )