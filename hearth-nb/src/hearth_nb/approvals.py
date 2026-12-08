"""Confirmation gate: persisted approvals (HEA-239), code-driven prompts (HEA-224)."""

from __future__ import annotations

import contextvars
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from hearth_nb.approval_prompt import (
    approval_summary_for_gated_tool,
    format_gate_approval_prompt,
)
from hearth_nb.approvals_store import ApprovalRow, ApprovalsStore, ApprovalStatus, ClaimKind

_APPROVAL_USER_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "hearth_nb_approval_user_id",
    default="",
)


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

_PAYLOAD_META_KEYS = frozenset({
    "impact",
    "summary",
    "_hearth_chat_id",
    "action_id",
    "supersedes_action_id",
    "confirm_shown",
    "confirm_prompt",
    "_hearth_shortcut_approved",
})

_BOUND_CONFIRMATION = re.compile(
    r"^\s*(yes|no|y|n)\s*:\s*([0-9A-Za-z_-]+)\s*$",
    re.IGNORECASE,
)

_EXPIRED_MESSAGE = "That approval has expired. I did not run the action."
_FORGED_MESSAGE = "That confirmation does not match a pending approval. I did not run anything."


def bind_approval_user_id(user_id: str) -> contextvars.Token[str]:
    return _APPROVAL_USER_ID.set(str(user_id))


def current_approval_user_id(chat_id: str) -> str:
    bound = _APPROVAL_USER_ID.get()
    return bound if bound else str(chat_id)


def parse_confirmation(text: str) -> bool | None:
    t = text.strip()
    if YES_PATTERNS.match(t):
        return True
    if NO_PATTERNS.match(t):
        return False
    return None


def parse_bound_confirmation(text: str) -> tuple[bool, str | None] | None:
    """Return ``(approved, approval_id or None)``. None when ``text`` is not a confirmation."""
    match = _BOUND_CONFIRMATION.match(text.strip())
    if match:
        word = match.group(1).lower()
        return (word in {"y", "yes"}, match.group(2))
    decision = parse_confirmation(text)
    if decision is None:
        return None
    return (decision, None)


def approvable_tool_names() -> frozenset[str]:
    """Tools that use persisted ids and the fixed executor registry (destructive + send)."""
    from hearth_nb.tools.tool_impact import TOOL_IMPACT_BY_NAME

    gated_tags = {ImpactTag.DESTRUCTIVE.value, ImpactTag.OUTBOUND.value}
    return frozenset(
        name
        for name, tag in TOOL_IMPACT_BY_NAME.items()
        if tag in gated_tags
    )


def uses_bound_approval_id(action_type: str) -> bool:
    if action_type in approvable_tool_names():
        return True
    from hearth_nb.tools.shortcuts import nb_shortcuts_enabled

    return action_type == "run_shortcut" and nb_shortcuts_enabled()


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


def _shortcut_confirm_reply(pending: "PendingAction") -> str:
    prompt = str(pending.payload.get("confirm_prompt") or "").strip()
    if prompt:
        return prompt
    return format_gate_approval_prompt(pending)


def _stale_approval_reply(pending: "PendingAction") -> str:
    prompt = str(pending.payload.get("confirm_prompt") or "").strip()
    if prompt and "no longer valid" in prompt and "not run" in prompt:
        return prompt
    lead = "The previous approval is no longer valid. I did not run it."
    if prompt:
        return f"{lead}\n\n{prompt}"
    return lead


def _tool_args_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k not in _PAYLOAD_META_KEYS}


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
    """Compatibility alias: one sqlite file via :mod:`hearth_nb.approvals_store`."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self._inner = ApprovalsStore.open(db_path=db_path or ":memory:")


class ApprovalGate:
    def __init__(self, memory: PendingApprovalStore | ApprovalsStore) -> None:
        if isinstance(memory, PendingApprovalStore):
            self._store = memory._inner
        else:
            self._store = memory
        self._executors: dict[str, ActionExecutor] = {}

    @property
    def store(self) -> ApprovalsStore:
        return self._store

    def register_executor(self, action_type: str, executor: ActionExecutor) -> None:
        from hearth_nb.tools.registry import TOOL_IMPACT

        if (
            action_type not in TOOL_IMPACT
            and action_type != "skill_enable"
            and not action_type.startswith("mcp_")
        ):
            raise ValueError(f"Refusing unregistered executor for {action_type!r}")
        self._executors[action_type] = executor

    def has_pending(self, chat_id: str) -> bool:
        return self._store.has_pending(str(chat_id))

    def _pending_from_row(self, row: ApprovalRow) -> PendingAction:
        try:
            impact = ImpactTag(row.impact)
        except ValueError:
            impact = ImpactTag.OUTBOUND
        payload = dict(row.args)
        payload.update(row.extra)
        payload["impact"] = impact.value
        payload["summary"] = row.description
        payload["action_id"] = row.id
        payload.setdefault("confirm_shown", False)
        payload.setdefault("confirm_prompt", "")
        if row.extra.get("supersedes_action_id"):
            payload["supersedes_action_id"] = row.extra["supersedes_action_id"]
        return PendingAction(
            row.tool,
            impact,
            row.description,
            payload,
            action_id=row.id,
            supersedes_action_id=str(row.extra.get("supersedes_action_id") or ""),
            confirm_shown=bool(row.extra.get("confirm_shown")),
        )

    def get_pending(self, chat_id: str) -> PendingAction | None:
        row = self._store.get_pending_for_chat(str(chat_id))
        if row is None:
            return None
        if row.status != ApprovalStatus.PENDING.value:
            return None
        return self._pending_from_row(row)

    def mark_confirm_shown(self, chat_id: str) -> None:
        row = self._store.get_pending_for_chat(str(chat_id))
        if row is None:
            return
        extra = dict(row.extra)
        if extra.get("confirm_shown") is True:
            return
        extra["confirm_shown"] = True
        self._store.update_extra(row.id, extra)

    def request(
        self,
        chat_id: str,
        *,
        action_type: str,
        impact: ImpactTag,
        summary: str,
        payload: dict[str, Any] | None = None,
        user_id: str | None = None,
    ) -> str:
        body = dict(payload or {})
        body.pop("_hearth_shortcut_approved", None)
        uid = str(user_id or current_approval_user_id(chat_id))
        tool_args = _tool_args_from_payload(body)
        description = approval_summary_for_gated_tool(action_type, tool_args) or summary
        replaced: str | None = None
        extra: dict[str, Any] = {"confirm_shown": False}
        existing = self.get_pending(chat_id)
        if uses_bound_approval_id(action_type) and existing is not None:
            if action_type == "run_shortcut" and existing.action_type == "run_shortcut":
                extra["supersedes_action_id"] = existing.action_id or "previous"
                replaced = existing.summary

        prompt = _approval_prompt_text(impact, description, replaced_summary=replaced)
        extra["confirm_prompt"] = prompt

        approval_id = self._store.insert_pending(
            tool=action_type,
            args=tool_args,
            description=description,
            impact=impact.value,
            chat_id=str(chat_id),
            user_id=uid,
            extra=extra,
        )
        body["impact"] = impact.value
        body["summary"] = description
        body["action_id"] = approval_id
        body["confirm_shown"] = False
        body["confirm_prompt"] = prompt
        if extra.get("supersedes_action_id"):
            body["supersedes_action_id"] = extra["supersedes_action_id"]
        return prompt

    def _executor_for(self, tool: str) -> ActionExecutor | None:
        if tool not in self._executors:
            return None
        from hearth_nb.tools.registry import TOOL_IMPACT

        if tool in approvable_tool_names():
            return self._executors[tool]
        if tool in TOOL_IMPACT or tool == "skill_enable" or tool.startswith("mcp_"):
            return self._executors[tool]
        return None

    def _run_executor(self, row: ApprovalRow) -> str:
        executor = self._executor_for(row.tool)
        if executor is None:
            self._store.mark_executed(row.id, "")
            raise RuntimeError(f"No executor for {row.tool!r}")
        args = dict(row.args)
        args["_hearth_chat_id"] = row.chat_id
        args["impact"] = row.impact
        args["summary"] = row.description
        try:
            outcome = executor(args)
        except Exception:
            self._store.mark_executed(row.id, "")
            raise
        self._store.mark_executed(row.id, outcome)
        return outcome

    def execute_approved_row(self, row: ApprovalRow) -> str:
        if row.status == ApprovalStatus.EXECUTED.value and row.outcome_message is not None:
            return row.outcome_message
        kind, claimed = self._store.claim_for_execution(
            row.id,
            chat_id=row.chat_id,
            user_id=row.user_id,
        )
        if kind == "replay" and claimed and claimed.outcome_message is not None:
            return claimed.outcome_message
        if kind != "ok" or claimed is None:
            raise RuntimeError("execute_approved_row called without a claimable row")
        return self._run_executor(claimed)

    def execute_approved(self, chat_id: str, *, user_id: str | None = None) -> str:
        uid = str(user_id or current_approval_user_id(chat_id))
        kind, row = self._store.claim_latest_for_execution(chat_id=str(chat_id), user_id=uid)
        return self._handle_claim_execute(kind, row)

    def _handle_claim_execute(self, kind: ClaimKind, row: ApprovalRow | None) -> str:
        if kind == "expired":
            return _EXPIRED_MESSAGE
        if kind == "forged":
            return _FORGED_MESSAGE
        if kind == "replay" and row and row.outcome_message is not None:
            return row.outcome_message
        if kind != "ok" or row is None:
            raise RuntimeError("No pending approval to execute")
        return self._run_executor(row)

    def clear(self, chat_id: str) -> None:
        pending = self._store.get_pending_for_chat(str(chat_id))
        if pending is None:
            return
        self._store.claim_for_deny(
            pending.id,
            chat_id=pending.chat_id,
            user_id=pending.user_id,
        )

    def handle_user_reply(
        self,
        chat_id: str,
        text: str,
        *,
        user_id: str | None = None,
    ) -> str | None:
        uid = str(user_id or current_approval_user_id(chat_id))
        parsed = parse_bound_confirmation(text)
        if parsed is not None and parsed[1] is not None:
            return self._handle_direct_bound_id(
                chat_id,
                text,
                approved=parsed[0],
                approval_id=parsed[1],
                user_id=uid,
            )
        pending = self.get_pending(chat_id)
        if pending is None:
            return None
        if uses_bound_approval_id(pending.action_type):
            return self._handle_bound_reply(chat_id, pending, text, user_id=uid)
        return self._handle_plain_reply(chat_id, pending, text, user_id=uid)

    def _handle_direct_bound_id(
        self,
        chat_id: str,
        text: str,
        *,
        approved: bool,
        approval_id: str,
        user_id: str,
    ) -> str:
        pending = self.get_pending(chat_id)
        if pending is not None and approval_id != pending.action_id:
            return _stale_approval_reply(pending)
        row = self._store.get_by_id(approval_id)
        if row is None:
            return _FORGED_MESSAGE
        if not approved:
            if pending is not None and approval_id == pending.action_id:
                return self._deny_row(row, user_id=user_id)
            return _stale_approval_reply(pending) if pending else _FORGED_MESSAGE
        if (
            pending is not None
            and pending.action_type == "run_shortcut"
            and not pending.confirm_shown
        ):
            return _shortcut_confirm_reply(pending)
        kind, claimed = self._store.claim_for_execution(
            approval_id,
            chat_id=str(chat_id),
            user_id=user_id,
        )
        if kind == "gone" and pending is not None:
            return _stale_approval_reply(pending)
        return self._handle_claim_execute(kind, claimed)

    def _handle_bound_reply(
        self,
        chat_id: str,
        pending: PendingAction,
        text: str,
        *,
        user_id: str,
    ) -> str:
        parsed = parse_bound_confirmation(text)
        if parsed is None:
            return (
                f"I still need an explicit yes or no before I ({pending.impact.value}): "
                f"{pending.summary}\n\nReply **yes** to proceed, or **no** to cancel."
            )
        approved, bound_id = parsed
        if bound_id is not None:
            row = self._store.get_by_id(bound_id)
            if row is None or row.id != pending.action_id:
                if row and row.id != pending.action_id:
                    return _stale_approval_reply(pending)
                return _FORGED_MESSAGE
            if not approved:
                return self._deny_row(row, user_id=user_id)
            if pending.action_type == "run_shortcut" and not pending.confirm_shown:
                return _shortcut_confirm_reply(pending)
            kind, claimed = self._store.claim_for_execution(
                bound_id,
                chat_id=str(chat_id),
                user_id=user_id,
            )
            return self._handle_claim_execute(kind, claimed)

        if not approved:
            return self._deny_pending(chat_id, pending, user_id=user_id)
        if pending.action_type == "run_shortcut" and not pending.confirm_shown:
            return _shortcut_confirm_reply(pending)
        kind, row = self._store.claim_latest_for_execution(
            chat_id=str(chat_id),
            user_id=user_id,
        )
        return self._handle_claim_execute(kind, row)

    def _handle_plain_reply(
        self,
        chat_id: str,
        pending: PendingAction,
        text: str,
        *,
        user_id: str,
    ) -> str:
        decision = parse_confirmation(text)
        if decision is True:
            kind, row = self._store.claim_latest_for_execution(
                chat_id=str(chat_id),
                user_id=user_id,
            )
            return self._handle_claim_execute(kind, row)
        if decision is False:
            return self._deny_pending(chat_id, pending, user_id=user_id)
        return (
            f"I still need an explicit yes or no before I ({pending.impact.value}): "
            f"{pending.summary}\n\nReply **yes** to proceed, or **no** to cancel."
        )

    def _deny_row(self, row: ApprovalRow, *, user_id: str) -> str:
        kind, denied = self._store.claim_for_deny(
            row.id,
            chat_id=row.chat_id,
            user_id=user_id,
        )
        if kind == "expired":
            return _EXPIRED_MESSAGE
        if kind == "forged":
            return _FORGED_MESSAGE
        pending = self._pending_from_row(denied) if denied else None
        if pending is None:
            return _FORGED_MESSAGE
        return self._denied_copy(pending)

    def _deny_pending(
        self,
        chat_id: str,
        pending: PendingAction,
        *,
        user_id: str,
    ) -> str:
        kind, row = self._store.claim_latest_for_deny(chat_id=str(chat_id), user_id=user_id)
        if kind == "expired":
            return _EXPIRED_MESSAGE
        if kind == "forged":
            return _FORGED_MESSAGE
        if kind != "ok":
            return self._denied_copy(pending)
        return self._denied_copy(pending)

    def _denied_copy(self, pending: PendingAction) -> str:
        from hearth_nb.approval_outcome_reply import (
            approval_denied_reply_for_action,
            denied_reply_enabled,
        )

        if denied_reply_enabled():
            return approval_denied_reply_for_action(pending.action_type)
        return f"Cancelled. I did **not** run: {pending.summary}"