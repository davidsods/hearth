"""Confirmation gate (ported from ``hearth_daemon.approvals``; sqlite store, no hearth-daemon dep)."""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from hearth_nb.store.db import lookup_hearth_handle, open_hearth_connection
from hearth_nb.store.migrate import apply_migrations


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


def parse_confirmation(text: str) -> bool | None:
    t = text.strip()
    if YES_PATTERNS.match(t):
        return True
    if NO_PATTERNS.match(t):
        return False
    return None


_BOUND_CONFIRMATION = re.compile(
    r"^\s*(yes|no|y|n)\s*:\s*([0-9a-fA-F]+)\s*$",
    re.IGNORECASE,
)


def parse_bound_confirmation(text: str) -> tuple[bool, str | None] | None:
    """Return ``(approved, action_id or None)``. None when ``text`` is not a confirmation.

    A button sends ``yes:<action_id>`` or ``no:<action_id>``. Plain yes/no has no id.
    """
    match = _BOUND_CONFIRMATION.match(text.strip())
    if match:
        word = match.group(1).lower()
        return (word in {"y", "yes"}, match.group(2).lower())
    decision = parse_confirmation(text)
    if decision is None:
        return None
    return (decision, None)


def _approval_prompt_text(
    impact: ImpactTag,
    summary: str,
    *,
    replaced_summary: str | None,
) -> str:
    lead = ""
    if replaced_summary is not None:
        lead = (
            "The previous approval is no longer valid "
            f"(it was: {replaced_summary}). I will not run it.\n\n"
        )
    return (
        f"{lead}"
        f"I need your approval before I do this ({impact.value}):\n{summary}\n\n"
        "Reply **yes** to proceed, or **no** to cancel."
    )


def _run_shortcut_binding(action_type: str) -> bool:
    """Action-id confirms apply only while Apple Shortcuts are enabled.

    Other gated tools keep the plain yes/no path, including when the shortcut
    flag is off, so their prompts and buttons stay the same as before.
    """
    if action_type != "run_shortcut":
        return False
    from hearth_nb.tools.shortcuts import nb_shortcuts_enabled

    return nb_shortcuts_enabled()


def _shortcut_confirm_reply(pending: "PendingAction") -> str:
    """The confirm the user must see before a shortcut yes can run."""
    prompt = str(pending.payload.get("confirm_prompt") or "").strip()
    if prompt:
        return prompt
    return _approval_prompt_text(pending.impact, pending.summary, replaced_summary=None)


def _stale_approval_reply(pending: "PendingAction") -> str:
    prompt = str(pending.payload.get("confirm_prompt") or "").strip()
    if prompt and "no longer valid" in prompt and "not run" in prompt:
        return prompt
    lead = "The previous approval is no longer valid. I did not run it."
    if prompt:
        return f"{lead}\n\n{prompt}"
    return lead


@dataclass(frozen=True)
class PendingAction:
    action_type: str
    impact: ImpactTag
    summary: str
    payload: dict[str, Any]
    action_id: str = ""
    supersedes_action_id: str = ""
    confirm_shown: bool = False


ActionExecutor = Callable[[dict[str, Any]], str]


class PendingApprovalStore:
    def __init__(self, db_path: Path | str | None = None) -> None:
        self._lock = threading.RLock()
        if db_path is None:
            self._conn = sqlite3.connect(":memory:", check_same_thread=False)
            apply_migrations(self._conn)
            self._conn.commit()
        else:
            path = Path(db_path).expanduser()
            shared = lookup_hearth_handle(path)
            if shared is not None:
                self._conn = shared.conn
                self._lock = shared.lock
            else:
                self._conn = open_hearth_connection(path)
        self._conn.row_factory = sqlite3.Row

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
                "SELECT action_type,payload_json FROM pending_approvals WHERE chat_id=?",
                (str(chat_id),),
            ).fetchone()
        if not row:
            return None
        payload = json.loads(str(row["payload_json"]))
        return (str(row["action_type"]), payload) if isinstance(payload, dict) else None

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
        return self._memory.get_pending_approval(chat_id) is not None

    def get_pending(self, chat_id: str) -> PendingAction | None:
        raw = self._memory.get_pending_approval(chat_id)
        if raw is None:
            return None
        action_type, payload = raw
        try:
            impact = ImpactTag(str(payload.get("impact", ImpactTag.OUTBOUND.value)))
        except ValueError:
            impact = ImpactTag.OUTBOUND
        return PendingAction(
            action_type,
            impact,
            str(payload.get("summary", action_type)),
            payload,
            action_id=str(payload.get("action_id") or ""),
            supersedes_action_id=str(payload.get("supersedes_action_id") or ""),
            confirm_shown=bool(payload.get("confirm_shown")),
        )

    def mark_confirm_shown(self, chat_id: str) -> None:
        """Record that the current pending confirm text was included in a user reply."""
        raw = self._memory.get_pending_approval(chat_id)
        if raw is None:
            return
        action_type, payload = raw
        if payload.get("confirm_shown") is True:
            return
        updated = dict(payload)
        updated["confirm_shown"] = True
        self._memory.save_pending_approval(chat_id, action_type, updated)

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
        body.pop("_hearth_shortcut_approved", None)
        body["impact"] = impact.value
        body["summary"] = summary
        replaced: str | None = None
        if _run_shortcut_binding(action_type):
            existing = self.get_pending(chat_id)
            body["action_id"] = secrets.token_hex(8)
            body["confirm_shown"] = False
            if existing is not None and existing.action_type == "run_shortcut":
                body["supersedes_action_id"] = existing.action_id or "previous"
                replaced = existing.summary
            else:
                body.pop("supersedes_action_id", None)
            prompt = _approval_prompt_text(impact, summary, replaced_summary=replaced)
            body["confirm_prompt"] = prompt
        else:
            for key in (
                "action_id",
                "confirm_shown",
                "supersedes_action_id",
                "confirm_prompt",
            ):
                body.pop(key, None)
            prompt = _approval_prompt_text(impact, summary, replaced_summary=None)
        self._memory.save_pending_approval(chat_id, action_type, body)
        return prompt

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
        pending = self.get_pending(chat_id)
        if pending is None:
            return None
        if not _run_shortcut_binding(pending.action_type):
            return self._handle_plain_reply(chat_id, pending, text)
        parsed = parse_bound_confirmation(text)
        if parsed is None:
            return (
                f"I still need an explicit yes or no before I ({pending.impact.value}): "
                f"{pending.summary}\n\nReply **yes** to proceed, or **no** to cancel."
            )
        approved, bound_id = parsed
        if bound_id is not None and bound_id != pending.action_id:
            # A button for a replaced shortcut must not run or cancel the new one.
            # The new confirm stays unshown until that text is actually sent.
            return _stale_approval_reply(pending)
        if not approved:
            return self._deny_pending(chat_id, pending)
        if not pending.confirm_shown:
            # A yes that arrives before the confirm is delivered must not run.
            # Returning the confirm does not count as showing it.
            return _shortcut_confirm_reply(pending)
        return self.execute_approved(chat_id)

    def _handle_plain_reply(self, chat_id: str, pending: PendingAction, text: str) -> str:
        """Yes/no handling used by every gated tool except an enabled shortcut run."""
        decision = parse_confirmation(text)
        if decision is True:
            return self.execute_approved(chat_id)
        if decision is False:
            return self._deny_pending(chat_id, pending)
        return (
            f"I still need an explicit yes or no before I ({pending.impact.value}): "
            f"{pending.summary}\n\nReply **yes** to proceed, or **no** to cancel."
        )

    def _deny_pending(self, chat_id: str, pending: PendingAction) -> str:
        self.clear(chat_id)
        from hearth_nb.approval_outcome_reply import (
            approval_denied_reply_for_action,
            denied_reply_enabled,
        )

        if denied_reply_enabled():
            return approval_denied_reply_for_action(pending.action_type)
        return f"Cancelled. I did **not** run: {pending.summary}"