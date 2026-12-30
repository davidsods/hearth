"""Confirmation gate: legacy in-memory/sqlite (main) or persisted rows (HEA-239)."""

from __future__ import annotations

import contextlib
import contextvars
import inspect
import json
import os
import re
import secrets
import sqlite3
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Awaitable, Callable

from hearth_nb.approval_prompt import (
    approval_summary_for_gated_tool,
    format_gate_approval_prompt,
)
from hearth_nb.approvals_store import (
    APPLE_NOTES_WRITE_ACTION,
    DECISION_MATRIX_SAVE_ACTION,
    BROWSER_APPROVAL_EXPIRED,
    BROWSER_APPROVAL_TOOLS,
    CALENDAR_APPROVAL_TOOLS,
    MEETING_FOLLOW_UP_ACTION,
    BILLS_LEDGER_ACTION,
    UPKEEP_LOG_ACTION,
    RECEIPT_VAULT_ACTION,
    DATA_EXPORT_ACTION,
    IMAGE_TOOLKIT_ACTION,
    PDF_TOOLKIT_ACTION,
    PASSWORD_READ_ACTION,
    PERSISTED_ONLY_APPROVAL_TOOLS,
    PHOTO_LIST_ADD_ACTION,
    ROUTINE_CHANGE_ACTION,
    SAVED_ARTICLE_DELETE_ACTION,
    SCHEDULE_PAGE_WATCH_APPROVAL_TTL_SECONDS,
    SEND_APPROVAL_TTL_SECONDS,
    SHEET_EXPORT_ACTION,
    ApprovalRow,
    ApprovalsStore,
    ApprovalStatus,
    ClaimKind,
    _BROWSER_PLANS,
    approval_deadline_elapsed,
)
from hearth_nb.flags import flag_env_value, nb_browser_actions_enabled
from hearth_nb.store.db import lookup_hearth_handle, open_hearth_connection
from hearth_nb.store.migrate import apply_migrations

PERSISTED_APPROVALS_FLAG = "HEARTH_NB_PERSISTED_APPROVALS_ENABLED"

# An empty binding means the turn has no verified sender. None means no turn is bound.
_APPROVAL_USER_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "hearth_nb_approval_user_id",
    default=None,
)
_TELEGRAM_REPLY_IDS: contextvars.ContextVar[tuple[int | None, int | None] | None] = (
    contextvars.ContextVar("hearth_nb_telegram_reply_ids", default=None)
)
_TELEGRAM_VOICE_REPLY = contextvars.ContextVar("hearth_nb_telegram_voice_reply", default=False)
_TELEGRAM_CALLBACK_PROOF: contextvars.ContextVar[tuple[str, str, int, str] | None] = (
    contextvars.ContextVar("hearth_nb_telegram_callback_proof", default=None)
)

_APPROVAL_REQUESTS: contextvars.ContextVar[tuple[ApprovalGate, str, list[str]] | None] = (
    contextvars.ContextVar("hearth_nb_approval_requests", default=None)
)


@contextlib.contextmanager
def capture_approval_requests(gate: ApprovalGate, chat_id: str) -> Iterator[list[str]]:
    """Collect IDs written by this turn, including calls through copied worker contexts."""
    ids: list[str] = []
    token = _APPROVAL_REQUESTS.set((gate, chat_id, ids))
    try:
        yield ids
    finally:
        _APPROVAL_REQUESTS.reset(token)


_APPROVAL_AT_TURN_START: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "hearth_nb_approval_at_turn_start", default=None
)


@contextlib.contextmanager
def approval_seen_at_turn_start(approval_id: str) -> Iterator[None]:
    """HEA-465: record which approval (``""`` for none) existed when this turn began."""
    token = _APPROVAL_AT_TURN_START.set(approval_id)
    try:
        yield
    finally:
        _APPROVAL_AT_TURN_START.reset(token)


def approval_appeared_mid_turn(approval_id: str) -> bool:
    """True when another request wrote this approval after the turn began."""
    seen = _APPROVAL_AT_TURN_START.get()
    return seen is not None and approval_id != seen


async def resolve_approval_reply(reply):
    return await reply if inspect.isawaitable(reply) else reply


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
    "confirm_delivered_at",
    "confirm_message_id",
    "send_confirm_delivered_message_id",
    "send_confirm_message_ids",
    "calendar_typed_reply_message_ids",
    "confirm_prompt",
    "_hearth_shortcut_approved",
    "_hearth_send_delivery_token",
    "_send_payload_hash",
    "_hearth_approval_user_id",
    "shortcut_uuid",
})

_BOUND_CONFIRMATION_LEGACY = re.compile(
    r"^\s*(yes|no|y|n)\s*:\s*([0-9a-fA-F]+)\s*$",
    re.IGNORECASE,
)
_BOUND_CONFIRMATION_PERSISTED = re.compile(
    r"^\s*(yes|no|y|n)\s*:\s*([0-9A-Za-z_-]+)\s*$",
    re.IGNORECASE,
)

_EXPIRED_MESSAGE = "That approval has expired. I did not run the action."
_TELEGRAM_EXPIRED_MESSAGE = "That request expired, ask me again."
_FORGED_MESSAGE = "That confirmation does not match a pending approval. I did not run anything."
_BROWSER_CANCELLED_MESSAGE = "Cancelled. Request the browser action again for a new confirmation."
_IN_FLIGHT_MESSAGE = "That action is already running."
_APPROVAL_CHANGED_MESSAGE = "That approval changed. Please review the current request and confirm again."


def persisted_approvals_enabled() -> bool:
    return flag_env_value(PERSISTED_APPROVALS_FLAG)


def bind_approval_user_id(user_id: str) -> contextvars.Token[str | None]:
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


def _bound_confirmation_pattern() -> re.Pattern[str]:
    if persisted_approvals_enabled():
        return _BOUND_CONFIRMATION_PERSISTED
    from hearth_nb.apple_reminders import nb_apple_reminders_enabled
    from hearth_nb.calendar_write import nb_calendar_write_enabled
    from hearth_nb.send.flags import nb_send_enabled
    from hearth_nb.tools.shortcuts import nb_shortcuts_enabled

    if (
        nb_shortcuts_enabled()
        or nb_apple_reminders_enabled()
        or nb_calendar_write_enabled()
        or nb_send_enabled()
    ):
        return _BOUND_CONFIRMATION_PERSISTED
    return _BOUND_CONFIRMATION_LEGACY


def pending_confirm_delivered(pending: "PendingAction") -> bool:
    return bool(pending.payload.get("confirm_delivered_at"))


def parse_bound_confirmation(text: str) -> tuple[bool, str | None] | None:
    """Return ``(approved, approval_id or None)``. None when ``text`` is not a confirmation."""
    t = text.strip()
    pattern = _bound_confirmation_pattern()
    match = pattern.match(t)
    legacy_match = bool(match and pattern is _BOUND_CONFIRMATION_LEGACY)
    if not match and pattern is _BOUND_CONFIRMATION_LEGACY:
        match = _BOUND_CONFIRMATION_PERSISTED.match(t)
    if match:
        word = match.group(1).lower()
        action_id = match.group(2)
        if not persisted_approvals_enabled() and legacy_match:
            action_id = action_id.lower()
        return (word in {"y", "yes"}, action_id)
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
    if action_type in BROWSER_APPROVAL_TOOLS:
        return nb_browser_actions_enabled()
    if _organize_binding(action_type) or action_type in PERSISTED_ONLY_APPROVAL_TOOLS:
        return True
    if persisted_approvals_enabled():
        if action_type in approvable_tool_names():
            return True
        from hearth_nb.apple_reminders import nb_apple_reminders_enabled
        from hearth_nb.tools.shortcuts import nb_shortcuts_enabled

        if action_type == "run_shortcut" and nb_shortcuts_enabled():
            return True
        if action_type == "apple_reminders_add" and nb_apple_reminders_enabled():
            return True
        return _organize_binding(action_type)
    return _legacy_bound_reply(action_type)


def _run_shortcut_binding(action_type: str) -> bool:
    if action_type != "run_shortcut":
        return False
    from hearth_nb.tools.shortcuts import nb_shortcuts_enabled

    return nb_shortcuts_enabled()


def _apple_reminders_binding(action_type: str) -> bool:
    if action_type != "apple_reminders_add":
        return False
    from hearth_nb.apple_reminders import nb_apple_reminders_enabled

    return nb_apple_reminders_enabled()


def _organize_binding(action_type: str) -> bool:
    return action_type == "apply_file_organize_plan"


def _legacy_bound_reply(action_type: str) -> bool:
    return (
        _run_shortcut_binding(action_type)
        or _apple_reminders_binding(action_type)
        or _organize_binding(action_type)
        or action_type in CALENDAR_APPROVAL_TOOLS
    )


# Named opt-outs only; empty unless a tool truly cannot use the delivered-confirm gate.
CONFIRM_DELIVERY_OPT_OUT: frozenset[str] = frozenset()


def requires_confirm_delivery(action_type: str | None) -> bool:
    """Fail-closed: every approval action type requires delivery unless explicitly opted out."""
    if action_type in CONFIRM_DELIVERY_OPT_OUT:
        return False
    return True


def require_confirm_delivered(pending: "PendingAction") -> bool:
    """True when execution may proceed (confirm text was delivered to the user)."""
    if not requires_confirm_delivery(pending.action_type):
        return True
    return pending_confirm_delivered(pending)


def should_block_undelivered_confirm(
    pending: "PendingAction",
    *,
    user_id: str,
    reply_chat_id: str | None = None,
    approval_chat_id: str | None = None,
) -> bool:
    """True when this user must see the confirm again before a claim may run."""
    owner = str(pending.user_id or "")
    if owner and owner != str(user_id):
        return False
    if (
        reply_chat_id is not None
        and approval_chat_id is not None
        and str(approval_chat_id) != str(reply_chat_id)
    ):
        return False
    return requires_confirm_delivery(pending.action_type) and not pending_confirm_delivered(
        pending
    )


def _side_store_binding(action_type: str) -> bool:
    """Tools that use the shared persisted ApprovalsStore with the global flag off."""
    if action_type in BROWSER_APPROVAL_TOOLS:
        return nb_browser_actions_enabled()
    return action_type in PERSISTED_ONLY_APPROVAL_TOOLS or _legacy_bound_reply(action_type)


def _approval_prompt_text(
    impact: ImpactTag,
    summary: str,
    *,
    replaced_summary: str | None,
    approval_id: str | None = None,
) -> str:
    lead = ""
    if replaced_summary is not None:
        lead = (
            "The previous approval is no longer valid "
            f"(it was: {replaced_summary}). I will not run it.\n\n"
        )
    yes = f"yes:{approval_id}" if approval_id else "yes"
    no = f"no:{approval_id}" if approval_id else "no"
    from hearth_nb.channels.telegram_confirm import nb_confirm_buttons_enabled

    if nb_confirm_buttons_enabled() and approval_id:
        return (
            f"{lead}"
            f"I need your approval before I do this ({impact.value}):\n{summary}\n\n"
            f"Tap **Do it** or **Cancel**, or reply **{yes}** to proceed, or **{no}** to cancel."
        )
    return (
        f"{lead}"
        f"I need your approval before I do this ({impact.value}):\n{summary}\n\n"
        f"Reply **{yes}** to proceed, or **no** to cancel."
    )


def _shortcut_confirm_reply(pending: "PendingAction") -> str:
    prompt = str(pending.payload.get("confirm_prompt") or "").strip()
    if pending.action_type in BROWSER_APPROVAL_TOOLS and not prompt:
        return _FORGED_MESSAGE
    reply = prompt or format_gate_approval_prompt(pending)
    if pending.action_type == "send_outbound_message":
        return SendApprovalReshow(reply, pending.action_id)
    return ApprovalReshow(reply, pending.action_id) if pending.action_id else reply


def _stale_approval_reply(pending: "PendingAction") -> str:
    prompt = str(pending.payload.get("confirm_prompt") or "").strip()
    if "no longer valid" not in prompt or "not run" not in prompt:
        lead = "The previous approval is no longer valid. I did not run it."
        prompt = f"{lead}\n\n{prompt}" if prompt else lead
    if pending.action_type == "send_outbound_message":
        return SendApprovalReshow(prompt, pending.action_id)
    return ApprovalReshow(prompt, pending.action_id) if pending.action_id else prompt


class _BrowserCallbackRefusal(str):
    """A browser callback response that leaves the confirmation keyboard intact."""


class ApprovalReshow(str):
    """Reply carrying the ID of the approval prompt it contains."""

    def __new__(cls, text: str, approval_id: str) -> ApprovalReshow:
        reply = super().__new__(cls, text)
        reply.approval_id = approval_id
        return reply


class SendApprovalReshow(ApprovalReshow):
    """Reshow of an outbound-send approval."""


def _tool_args_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k not in _PAYLOAD_META_KEYS}


def _enter_send_delivery_mint_for_tool(
    action_type: str,
    payload: dict[str, Any],
    *,
    chat_id: str,
    approval_id: str,
) -> contextvars.Token[Any] | None:
    if action_type != "send_outbound_message":
        return None
    from hearth_nb.send.delivery_approval import (
        SendDeliveryMintScope,
        bind_send_delivery_mint_scope,
        payload_hash_for_tool_args,
        _record_send_delivery_claim,
    )
    from hearth_nb.send.schema import SendValidationError

    args = _tool_args_from_payload(payload)
    stored = str(payload.get("_send_payload_hash") or "").strip()
    try:
        digest = payload_hash_for_tool_args(args)
    except SendValidationError:
        if stored:
            raise ValueError("approved send payload does not match the pending draft") from None
        return None
    if (stored or args.get("contact_draft_name")) and stored != digest:
        raise ValueError("approved send payload does not match the pending draft")
    aid = str(approval_id or payload.get("action_id") or chat_id).strip()
    if not _record_send_delivery_claim(approval_id=aid, chat_id=str(chat_id), payload_hash=digest):
        raise RuntimeError("send delivery already claimed for this approval")
    return bind_send_delivery_mint_scope(
        SendDeliveryMintScope(approval_id=aid, chat_id=str(chat_id), payload_hash=digest)
    )


def _reset_send_delivery_mint(token: contextvars.Token[Any] | None) -> None:
    if token is None:
        return
    from hearth_nb.send.delivery_approval import reset_send_delivery_mint_scope

    reset_send_delivery_mint_scope(token)


@dataclass(frozen=True)
class PendingAction:
    action_type: str
    impact: ImpactTag
    summary: str
    payload: dict[str, Any]
    action_id: str = ""
    supersedes_action_id: str = ""
    confirm_shown: bool = False
    user_id: str = ""


def pending_approval_owner_user_id(pending: PendingAction) -> str:
    owner = str(pending.user_id or "").strip()
    if owner:
        return owner
    return str(pending.payload.get("_hearth_approval_user_id") or "").strip()


def _matches_calendar_typed_reply(pending: PendingAction, text: str, reply_to: int) -> bool:
    proof = _TELEGRAM_REPLY_IDS.get()
    if not (
        pending.action_type in CALENDAR_APPROVAL_TOOLS
        and reply_to in pending.payload.get("calendar_typed_reply_message_ids", ())
        and proof is not None
        and proof[1] == reply_to
        and type(proof[0]) is int
        and proof[0] > 0
        and pending_approval_owner_user_id(pending) == _APPROVAL_USER_ID.get()
    ):
        return False
    if text.strip().lower() in {"yes", "no"}:
        return True
    decision = parse_bound_confirmation(text)
    return decision is not None and decision[1] == pending.action_id


def acting_user_may_change_pending_send(pending: PendingAction, acting_user_id: str) -> bool:
    owner = pending_approval_owner_user_id(pending)
    actor = str(acting_user_id or "").strip()
    if not owner:
        return bool(actor)
    return owner == actor


ActionExecutor = Callable[[dict[str, Any]], str]


class _LegacyPendingApprovalStore:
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
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO pending_approvals VALUES (?,?,?,?) "
                "ON CONFLICT(chat_id) DO UPDATE SET action_type=excluded.action_type,"
                "payload_json=excluded.payload_json, created_at=excluded.created_at",
                (str(chat_id), action_type, json.dumps(payload), ts),
            )
            # Both tables share hearth.db even if ApprovalsStore could not open.
            # Supersede sends in the same transaction as the legacy request.
            self._conn.execute(
                "UPDATE approvals SET status=? WHERE chat_id=? AND tool=? AND status=?",
                (ApprovalStatus.DENIED.value, str(chat_id), "send_outbound_message",
                 ApprovalStatus.PENDING.value),
            )

    def get_pending_approval(
        self, chat_id: str, *, approval_id: str | None = None
    ) -> tuple[str, dict[str, Any]] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT action_type,payload_json FROM pending_approvals WHERE chat_id=? "
                "AND (? IS NULL OR json_extract(payload_json, '$.action_id')=?)",
                (str(chat_id), approval_id, approval_id),
            ).fetchone()
        if not row:
            return None
        payload = json.loads(str(row["payload_json"]))
        return (str(row["action_type"]), payload) if isinstance(payload, dict) else None

    def clear_pending_approval(self, chat_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM pending_approvals WHERE chat_id=?", (str(chat_id),))
            self._conn.commit()

    def claim_pending_approval(
        self, chat_id: str, action_type: str, expected: dict[str, Any]
    ) -> tuple[str, dict[str, Any]] | None:
        """Delete only the checked approval, including its id and content in payload_json."""
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT action_type,payload_json FROM pending_approvals WHERE chat_id=?",
                (str(chat_id),),
            ).fetchone()
            if not row or str(row["action_type"]) != action_type:
                return None
            payload = json.loads(str(row["payload_json"]))
            if not isinstance(payload, dict) or (
                json.dumps(payload, sort_keys=True) != json.dumps(expected, sort_keys=True)
            ):
                return None
            cur = self._conn.execute(
                "DELETE FROM pending_approvals WHERE chat_id=? AND action_type=? AND payload_json=?",
                (str(chat_id), action_type, row["payload_json"]),
            )
            return (action_type, payload) if cur.rowcount == 1 else None

    def mark_confirm_delivered_if_pending(
        self,
        approval_id: str,
        *,
        chat_id: str,
        user_id: str,
        delivered_at: str,
        message_ids: list[int] | None,
    ) -> bool:
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT action_type,payload_json FROM pending_approvals WHERE chat_id=?",
                (str(chat_id),),
            ).fetchone()
            if row is None:
                return False
            payload = json.loads(str(row["payload_json"]))
            if not isinstance(payload, dict) or str(payload.get("action_id") or "") != approval_id:
                return False
            if str(payload.get("_hearth_approval_user_id") or user_id) != user_id:
                return False
            if not ApprovalsStore.record_confirm_delivery(payload, delivered_at, message_ids):
                return False
            cur = self._conn.execute(
                "UPDATE pending_approvals SET payload_json=? "
                "WHERE chat_id=? AND action_type=? AND payload_json=?",
                (json.dumps(payload), str(chat_id), row["action_type"], row["payload_json"]),
            )
            return cur.rowcount == 1


class PendingApprovalStore:
    """Legacy pending-approvals table when the flag is off; persisted store when on."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self._persisted = persisted_approvals_enabled()
        path = db_path or ":memory:"
        try:
            self._organize_store = ApprovalsStore.open(db_path=path)
        except (OSError, sqlite3.Error):
            self._organize_store = None
        self._legacy: _LegacyPendingApprovalStore | None = None
        if self._persisted:
            self._inner = self._organize_store
        else:
            self._inner = None
            try:
                self._legacy = _LegacyPendingApprovalStore(db_path)
            except (OSError, sqlite3.Error):
                if self._organize_store is not None:
                    raise

    @property
    def is_persisted(self) -> bool:
        return self._persisted

    @property
    def organize_store(self) -> ApprovalsStore | None:
        return self._organize_store


class ApprovalGate:
    def __init__(self, memory: PendingApprovalStore | ApprovalsStore) -> None:
        self._executors: dict[str, ActionExecutor] = {}
        self._organize_store: ApprovalsStore | None = None
        # A concurrent reply may still be claiming or recording its outcome.
        self._active_side_store: contextvars.ContextVar[ApprovalsStore | None] = (
            contextvars.ContextVar("hearth_nb_active_side_store", default=None)
        )
        if isinstance(memory, ApprovalsStore):
            self._uses_persisted_store = True
            self._base_store = memory
            self._organize_store = memory
            self._memory: _LegacyPendingApprovalStore | None = None
        elif isinstance(memory, PendingApprovalStore):
            self._organize_store = memory.organize_store
            self._uses_persisted_store = memory.is_persisted
            self._base_store = memory._inner
            self._memory = memory._legacy
        else:
            raise TypeError(f"unsupported approval store {type(memory)!r}")

    @property
    def _persisted(self) -> bool:
        return self._uses_persisted_store or self._active_side_store.get() is not None

    @property
    def _store(self) -> ApprovalsStore | None:
        return self._active_side_store.get() or self._base_store

    def _approval_store_for(self, action_type: str) -> ApprovalsStore | None:
        if _side_store_binding(action_type):
            return self._organize_store
        if self._persisted:
            return self._store
        return None

    @property
    def store(self) -> ApprovalsStore:
        if not self._persisted or self._store is None:
            raise RuntimeError("persisted approval store is not active")
        return self._store

    def register_executor(self, action_type: str, executor: ActionExecutor) -> None:
        if self._persisted:
            from hearth_nb.tools.registry import TOOL_IMPACT

            if (
                action_type not in TOOL_IMPACT
                and action_type not in PERSISTED_ONLY_APPROVAL_TOOLS
                and action_type != "skill_enable"
                and not action_type.startswith("mcp_")
            ):
                raise ValueError(f"Refusing unregistered executor for {action_type!r}")
        self._executors[action_type] = executor

    def has_pending(self, chat_id: str) -> bool:
        return self.get_pending(chat_id) is not None

    def get_pending(self, chat_id: str) -> PendingAction | None:
        return self._pending_for_user(chat_id, _APPROVAL_USER_ID.get())

    def _pending_for_user(self, chat_id: str, user_id: str | None) -> PendingAction | None:
        pending = self._get_pending(chat_id, approval_id=None)
        if (
            user_id is not None
            and pending is not None
            and pending.action_type == "send_outbound_message"
            and pending.user_id != user_id
        ):
            store = self._approval_store_for(pending.action_type)
            row = store.get_latest_pending(chat_id, user_id) if store is not None and user_id else None
            if row and row.tool == "send_outbound_message" and row.args.get("contact_draft_name"):
                return self._pending_from_row(row)
            if pending.payload.get("contact_draft_name"):
                return None
        return pending

    def get_pending_by_id(self, chat_id: str, approval_id: str) -> PendingAction | None:
        """Look up the named approval while it is still pending in this chat."""
        return self._get_pending(chat_id, approval_id=approval_id) if approval_id else None

    def _get_pending(self, chat_id: str, *, approval_id: str | None) -> PendingAction | None:
        if self._organize_store is not None:
            row = self._organize_store.get_pending_for_chat(str(chat_id), approval_id=approval_id)
            if row is not None and row.status == ApprovalStatus.PENDING.value:
                if _side_store_binding(row.tool):
                    return self._pending_from_row(row)
        if not self._persisted:
            return self._legacy_get_pending(chat_id, approval_id=approval_id)
        if self._store is None:
            return None
        row = self._store.get_pending_for_chat(str(chat_id), approval_id=approval_id)
        if row is None or row.status != ApprovalStatus.PENDING.value:
            return None
        if row.tool in BROWSER_APPROVAL_TOOLS and not nb_browser_actions_enabled():
            return None
        return self._pending_from_row(row)

    def _legacy_get_pending(
        self, chat_id: str, *, approval_id: str | None = None
    ) -> PendingAction | None:
        if self._memory is None:
            return None
        raw = self._memory.get_pending_approval(chat_id, approval_id=approval_id)
        if raw is None:
            return None
        action_type, payload = raw
        if action_type in PERSISTED_ONLY_APPROVAL_TOOLS:
            return None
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
            user_id=str(payload.get("_hearth_approval_user_id") or ""),
        )

    def _confirm_delivery_block_reply(
        self,
        pending: PendingAction,
        *,
        user_id: str,
        chat_id: str,
        approval_chat_id: str | None = None,
    ) -> str | None:
        if should_block_undelivered_confirm(
            pending,
            user_id=user_id,
            reply_chat_id=str(chat_id),
            approval_chat_id=approval_chat_id or str(chat_id),
        ):
            return _shortcut_confirm_reply(pending)
        return None

    def store_confirm_message_id(
        self,
        approval_id: str,
        *,
        chat_id: str,
        message_id: int | str,
    ) -> None:
        """Persist the Telegram message id that carries the confirm prompt (best effort)."""
        if not approval_id:
            return
        mid = str(message_id).strip()
        if not mid:
            return
        for store in (self._organize_store, self._store if self._persisted else None):
            if store is None:
                continue
            row = store.get_by_id(str(approval_id))
            if row is None or str(row.chat_id) != str(chat_id):
                continue
            if row.tool in BROWSER_APPROVAL_TOOLS:
                return  # The outbound receipt already carries the closing message ID.
            store.store_confirm_message_id(str(approval_id), mid)
            return

    def _approval_row_by_id(self, approval_id: str) -> ApprovalRow | None:
        for store in (self._organize_store, self._store if self._persisted else None):
            if store is None:
                continue
            row = store.get_by_id(str(approval_id))
            if row is not None:
                return row
        return None

    def handle_approval_callback(
        self,
        *,
        chat_id: str,
        user_id: str,
        approved: bool,
        approval_id: str,
        message_id: int | None,
        telegram_forwarded: bool = False,
    ) -> str | Awaitable[str]:
        """Claim a pending approval from a Telegram inline button (never routes to the model)."""
        uid = str(user_id or "")
        row = self._approval_row_by_id(str(approval_id))
        if row is not None and row.tool in BROWSER_APPROVAL_TOOLS:
            if (not nb_browser_actions_enabled() or telegram_forwarded or row.chat_id != str(chat_id)
                    or not uid or row.user_id != uid or type(message_id) is not int or message_id <= 0
                    or message_id not in row.extra.get("send_confirm_message_ids", ())):
                return _BrowserCallbackRefusal(_FORGED_MESSAGE)
            reply = self.handle_user_reply(
                chat_id, f"{'yes' if approved else 'no'}:{approval_id}", user_id=user_id,
                telegram_message_ids=(message_id, message_id), telegram_callback=True,
            ) or _FORGED_MESSAGE
            if isinstance(reply, str) and reply != _BROWSER_CANCELLED_MESSAGE:
                return _BrowserCallbackRefusal(reply)
            return reply
        if _TELEGRAM_CALLBACK_PROOF.get() is not None:
            return _BrowserCallbackRefusal(_FORGED_MESSAGE)
        # A browser confirm receipt cannot be used with another tool's approval ID.
        if (message_id is not None and self._organize_store is not None
                and self._organize_store.browser_confirmation_id(str(chat_id), message_id)):
            return _BrowserCallbackRefusal(_FORGED_MESSAGE)
        if not uid or row is None or str(row.chat_id) != str(chat_id) or str(row.user_id) != uid:
            return _FORGED_MESSAGE
        if row.tool == PASSWORD_READ_ACTION:
            return _FORGED_MESSAGE
        pending = self._pending_from_row(row)
        send = pending.action_type == "send_outbound_message"
        contact_draft = send and pending.payload.get("contact_draft_name")
        # Send buttons use the receipts for all delivered closing chunks.
        if (telegram_forwarded and (approved or send)) or (
            send and (
                message_id is None
                or message_id not in pending.payload.get("send_confirm_message_ids", ())
            )
        ):
            current = self._pending_for_user(chat_id, uid) if contact_draft else self.get_pending(chat_id)
            return _shortcut_confirm_reply(current) if current is not None else _FORGED_MESSAGE
        if not send:
            stored_mid = str(pending.payload.get("confirm_message_id") or "").strip()
            if not stored_mid and pending.payload.get("photo_save"):
                return _FORGED_MESSAGE
            if stored_mid and (message_id is None or str(message_id) != stored_mid):
                return _FORGED_MESSAGE
            if stored_mid and message_id is not None and str(message_id) == stored_mid:
                self.mark_confirm_delivered(
                    str(approval_id),
                    chat_id=str(chat_id),
                    user_id=uid,
                )
                pending = self._pending_from_row(row)
        store = self._approval_store_for(pending.action_type) or self._organize_store
        if store is None and self._persisted:
            store = self._store

        def _finish() -> str:
            current = self._approval_row_by_id(str(approval_id))
            if current is None:
                return _FORGED_MESSAGE
            subject = self._pending_from_row(current)
            if not approved:
                if current.tool == APPLE_NOTES_WRITE_ACTION:
                    reply = self._deny_row(current, user_id=uid)
                    return _TELEGRAM_EXPIRED_MESSAGE if reply == _EXPIRED_MESSAGE else reply
                if current.status == ApprovalStatus.EXECUTED.value:
                    return current.outcome_message or _FORGED_MESSAGE
                if current.status == ApprovalStatus.DENIED.value:
                    return self._denied_copy(subject)
                if current.status == ApprovalStatus.EXPIRED.value:
                    return _TELEGRAM_EXPIRED_MESSAGE
                if current.status == ApprovalStatus.PENDING.value:
                    return self._deny_row(current, user_id=uid)
                return _FORGED_MESSAGE
            outcome = self._handle_direct_bound_id(
                str(chat_id),
                self._pending_for_user(chat_id, uid) if contact_draft else self.get_pending(chat_id),
                approved=True,
                approval_id=str(approval_id),
                user_id=uid,
            )
            if outcome in {_EXPIRED_MESSAGE}:
                return _TELEGRAM_EXPIRED_MESSAGE
            return outcome

        if store is not None and (not self._persisted or self._store is not store):
            wrapped = self._with_persisted_store(store, _finish)
            return wrapped if wrapped is not None else _FORGED_MESSAGE
        if not self._persisted and store is None:
            text = f"{'yes' if approved else 'no'}:{approval_id}"
            legacy = self._legacy_handle_user_reply(
                str(chat_id), self.get_pending(chat_id), text, user_id=uid
            )
            return legacy or _FORGED_MESSAGE
        return _finish()

    def mark_confirm_delivered(
        self,
        approval_id: str,
        *,
        chat_id: str,
        user_id: str | None = None,
        message_ids: list[int] | None = None,
        typed_calendar_reply: bool = False,
    ) -> bool:
        """Record delivery or add keyboard-free Telegram targets for typed calendar replies."""
        if not approval_id:
            return False
        delivered_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        uid = str(user_id or current_approval_user_id(chat_id))

        def _try_store(store: ApprovalsStore | None) -> bool:
            if store is None:
                return False
            return store.mark_confirm_delivered_if_pending(
                str(approval_id),
                chat_id=str(chat_id),
                user_id=uid,
                delivered_at=delivered_at,
                message_ids=message_ids,
                typed_calendar_reply=typed_calendar_reply,
            )

        if _try_store(self._organize_store):
            return True
        if self._persisted and self._store is not None:
            if _try_store(self._store):
                return True
        if not typed_calendar_reply and not self._persisted and self._memory is not None:
            return self._memory.mark_confirm_delivered_if_pending(
                str(approval_id),
                chat_id=chat_id,
                user_id=uid,
                delivered_at=delivered_at,
                message_ids=message_ids,
            )
        return False

    def mark_confirm_shown(self, chat_id: str) -> None:
        pending = self.get_pending(chat_id)
        if pending is None or not pending.action_id:
            return
        self.mark_confirm_delivered(
            pending.action_id,
            chat_id=str(chat_id),
            user_id=pending.user_id or None,
        )

    def _browser_prompt(self, chat_id: str, impact: ImpactTag, summary: str, args: dict, approval_id: str) -> str:
        if args.get("value_length") is not None:
            summary += f"\n{args['field_label']}: <{args['value_length']} characters>"
        prompt = f"I need your approval before I do this ({impact.value}):\n{summary.strip()}\n\nReply **yes:{approval_id}** to proceed, or **no** to cancel."
        normalized = " ".join(prompt.casefold().split())
        return "" if any(value in normalized for value in _BROWSER_PLANS.get(approval_id, {}).get("values", {}).get(chat_id, ())) else prompt

    def _record_approval_request(self, chat_id: str, approval_id: str) -> None:
        capture = _APPROVAL_REQUESTS.get()
        if capture is not None and capture[0] is self and capture[1] == str(chat_id):
            capture[2].append(approval_id)

    def request(
        self,
        chat_id: str,
        *,
        action_type: str,
        impact: ImpactTag,
        summary: str,
        payload: dict[str, Any] | None = None,
        user_id: str | None = None,
        private_plan: dict[str, Any] | None = None,
        photo_save: bool = False,
    ) -> str:
        from hearth_nb.send_turn import in_media_caption_turn

        # Both legacy and persisted requests can supersede an existing approval.
        if in_media_caption_turn():
            return "Request this action in a text message. I did not change any approvals."
        if (
            user_id == ""
            or _APPROVAL_USER_ID.get() == ""
            or (action_type == PASSWORD_READ_ACTION and not user_id)
        ):
            return "Approval requires a verified sender. I did not change the approval."
        if action_type in BROWSER_APPROVAL_TOOLS:
            if not nb_browser_actions_enabled() or not user_id or private_plan is None or self._organize_store is None:
                return "I can't save a browser approval without a verified plan and sender."
            approval_id = self._organize_store.insert_pending(
                tool=action_type, args=payload or {}, description=summary, impact=impact.value,
                chat_id=chat_id, user_id=user_id, private_plan=private_plan,
                extra={"request_message_id": (_TELEGRAM_REPLY_IDS.get() or (None, None))[0]},
            )
            self._record_approval_request(chat_id, approval_id)
            return self._browser_prompt(chat_id, impact, summary, payload or {}, approval_id)
        if _organize_binding(action_type):
            store = self._approval_store_for(action_type)
            if store is None:
                return (
                    "I can't hold an approval for that organize plan right now. "
                    "I did not move any files."
                )
            return self._persisted_request(
                chat_id,
                action_type=action_type,
                impact=impact,
                summary=summary,
                payload=payload,
                user_id=user_id,
                store=store,
            )
        if _run_shortcut_binding(action_type):
            store = self._approval_store_for(action_type)
            if store is None:
                from hearth_nb.tools.shortcuts import MSG_APPROVALS_STORE_UNAVAILABLE

                return MSG_APPROVALS_STORE_UNAVAILABLE
            return self._persisted_request(
                chat_id,
                action_type=action_type,
                impact=impact,
                summary=summary,
                payload=payload,
                user_id=user_id,
                store=store,
            )
        if _apple_reminders_binding(action_type):
            from hearth_nb.apple_reminders import _MSG_STORE_UNAVAILABLE

            store = self._approval_store_for(action_type)
            if store is None:
                return _MSG_STORE_UNAVAILABLE
            return self._persisted_request(
                chat_id,
                action_type=action_type,
                impact=impact,
                summary=summary,
                payload=payload,
                user_id=user_id,
                store=store,
                photo_save=photo_save,
            )
        if action_type in PERSISTED_ONLY_APPROVAL_TOOLS:
            store = self._approval_store_for(action_type)
            if store is None:
                if action_type == PASSWORD_READ_ACTION:
                    return "I can't save a password lookup approval right now."
                if action_type == "send_outbound_message":
                    return "I can't save a send approval right now. I did not send anything."
                if action_type == APPLE_NOTES_WRITE_ACTION:
                    return "I can't save an Apple Notes approval right now."
                if action_type == PHOTO_LIST_ADD_ACTION:
                    return "I can't save a list approval right now."
                if action_type in {SHEET_EXPORT_ACTION, DECISION_MATRIX_SAVE_ACTION}:
                    return "I can't save an export approval right now. I did not write a file."
                if action_type == PDF_TOOLKIT_ACTION:
                    return "I can't save a PDF approval right now. I did not make a new file."
                if action_type == IMAGE_TOOLKIT_ACTION:
                    return "I can't save a picture approval right now. I did not make a new file."
                if action_type == RECEIPT_VAULT_ACTION:
                    return "I can't save an approval for your receipts right now. I did not change anything."
                if action_type == UPKEEP_LOG_ACTION:
                    return "I can't save an approval for your maintenance log right now. I did not change anything."
                if action_type == BILLS_LEDGER_ACTION:
                    return "I can't save an approval for your bills right now. I did not change anything."
                if action_type == DATA_EXPORT_ACTION:
                    return "I can't save an export approval right now. I did not write a file."
                if action_type == MEETING_FOLLOW_UP_ACTION:
                    return "I can't save a follow-up approval right now. I did not write anything."
                if action_type == SAVED_ARTICLE_DELETE_ACTION:
                    return "I can't save a delete approval right now. I did not delete anything."
                return "I can't save a calendar approval right now. I did not change your calendar."
            return self._persisted_request(
                chat_id,
                action_type=action_type,
                impact=impact,
                summary=summary,
                payload=payload,
                user_id=user_id,
                store=store,
                photo_save=photo_save,
            )
        # Side-store execution temporarily sets _persisted on a legacy gate.
        if self._memory is not None:
            return self._legacy_request(
                chat_id,
                action_type=action_type,
                impact=impact,
                summary=summary,
                payload=payload,
                user_id=user_id,
            )
        if self._store is None:
            return "I can't save an approval right now. I did not run the action."
        return self._persisted_request(
            chat_id,
            action_type=action_type,
            impact=impact,
            summary=summary,
            payload=payload,
            user_id=user_id,
            store=self._store,
        )

    def _legacy_request(
        self,
        chat_id: str,
        *,
        action_type: str,
        impact: ImpactTag,
        summary: str,
        payload: dict[str, Any] | None,
        user_id: str | None = None,
    ) -> str:
        assert self._memory is not None
        body = dict(payload or {})
        body.pop("_hearth_shortcut_approved", None)
        body["_hearth_approval_user_id"] = str(user_id or current_approval_user_id(chat_id))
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
        elif action_type == "send_outbound_message":
            from hearth_nb.send.delivery_approval import payload_hash_for_tool_args
            from hearth_nb.send.schema import SendValidationError

            body["action_id"] = secrets.token_hex(8)
            body["confirm_shown"] = False
            body.pop("confirm_delivered_at", None)
            body.pop("send_confirm_delivered_message_id", None)
            body.pop("send_confirm_message_ids", None)
            replaced_send: str | None = None
            existing_send = self.get_pending(chat_id)
            if (
                existing_send is not None
                and existing_send.action_type == "send_outbound_message"
            ):
                body["supersedes_action_id"] = existing_send.action_id or "previous"
                replaced_send = existing_send.summary
            try:
                body["_send_payload_hash"] = payload_hash_for_tool_args(
                    _tool_args_from_payload(body)
                )
            except SendValidationError:
                body.pop("_send_payload_hash", None)
            prompt = _approval_prompt_text(
                impact, summary, replaced_summary=replaced_send
            )
            body["confirm_prompt"] = prompt
        else:
            if action_type == "apply_file_organize_plan":
                body["action_id"] = secrets.token_hex(8)
            elif requires_confirm_delivery(action_type):
                body["action_id"] = secrets.token_hex(8)
                body["confirm_shown"] = False
            else:
                for key in (
                    "action_id",
                    "confirm_shown",
                    "supersedes_action_id",
                    "confirm_prompt",
                ):
                    body.pop(key, None)
            prompt = _approval_prompt_text(
                impact, summary, replaced_summary=None,
                approval_id=body.get("action_id") if _organize_binding(action_type) else None,
            )
            if requires_confirm_delivery(action_type):
                body["confirm_prompt"] = prompt
        if self._organize_store is None:
            self._memory.save_pending_approval(chat_id, action_type, body)
        else:
            with self._organize_store.supersede_persisted_on_legacy_save(chat_id):
                self._memory.save_pending_approval(chat_id, action_type, body)
        if approval_id := body.get("action_id"):
            self._record_approval_request(chat_id, approval_id)
        return prompt

    def _persisted_request(
        self,
        chat_id: str,
        *,
        action_type: str,
        impact: ImpactTag,
        summary: str,
        payload: dict[str, Any] | None,
        user_id: str | None,
        store: ApprovalsStore,
        photo_save: bool = False,
    ) -> str:
        body = dict(payload or {})
        body.pop("_hearth_shortcut_approved", None)
        uid = str(user_id or current_approval_user_id(chat_id))
        tool_args = _tool_args_from_payload(body)
        if action_type == "apple_reminders_add":
            description = summary
        else:
            description = approval_summary_for_gated_tool(action_type, tool_args) or summary
        replaced: str | None = None
        extra: dict[str, Any] = {
            "confirm_shown": False,
            "_hearth_approval_user_id": uid,
            **({"photo_save": True} if photo_save else {}),
        }
        contact_draft = action_type == "send_outbound_message" and tool_args.get("contact_draft_name")
        existing = (
            self._pending_for_user(chat_id, uid)
            if action_type == "send_outbound_message"
            else self.get_pending(chat_id)
        )
        if uses_bound_approval_id(action_type) and existing is not None:
            if action_type == "run_shortcut" and existing.action_type == "run_shortcut":
                extra["supersedes_action_id"] = existing.action_id or "previous"
                replaced = existing.summary
            elif (
                action_type == "send_outbound_message"
                and existing.action_type == "send_outbound_message"
            ):
                extra["supersedes_action_id"] = existing.action_id or "previous"
                replaced = existing.summary

        prompt = _approval_prompt_text(impact, description, replaced_summary=replaced)
        extra["confirm_prompt"] = prompt
        if action_type == "send_outbound_message":
            from hearth_nb.send.delivery_approval import payload_hash_for_tool_args
            from hearth_nb.send.schema import SendValidationError

            try:
                extra["_send_payload_hash"] = payload_hash_for_tool_args(tool_args)
            except SendValidationError:
                extra.pop("_send_payload_hash", None)

        ttl_seconds: int | None = None
        if _organize_binding(action_type):
            from hearth_nb.file_organize_config import organize_approval_ttl_seconds

            ttl_seconds = organize_approval_ttl_seconds()
        if action_type == "run_shortcut":
            from hearth_nb.tools.shortcuts import _SHORTCUT_APPROVAL_TTL_SECONDS

            ttl_seconds = _SHORTCUT_APPROVAL_TTL_SECONDS
        if action_type == "apple_reminders_add":
            from hearth_nb.apple_reminders import _APPROVAL_TTL_SECONDS

            ttl_seconds = _APPROVAL_TTL_SECONDS
        if action_type in CALENDAR_APPROVAL_TOOLS:
            from hearth_nb.calendar_write import _CALENDAR_APPROVAL_TTL_SECONDS

            ttl_seconds = _CALENDAR_APPROVAL_TTL_SECONDS
        elif action_type == "send_outbound_message":
            ttl_seconds = SEND_APPROVAL_TTL_SECONDS
        elif action_type in {"schedule_page_watch", APPLE_NOTES_WRITE_ACTION, ROUTINE_CHANGE_ACTION}:
            ttl_seconds = SCHEDULE_PAGE_WATCH_APPROVAL_TTL_SECONDS
        elif action_type in {PHOTO_LIST_ADD_ACTION, SHEET_EXPORT_ACTION, PDF_TOOLKIT_ACTION, IMAGE_TOOLKIT_ACTION, DATA_EXPORT_ACTION, BILLS_LEDGER_ACTION, UPKEEP_LOG_ACTION, RECEIPT_VAULT_ACTION, MEETING_FOLLOW_UP_ACTION, SAVED_ARTICLE_DELETE_ACTION, DECISION_MATRIX_SAVE_ACTION}:
            ttl_seconds = 300
        bound_approval_id = None
        if action_type == PASSWORD_READ_ACTION:
            bound_approval_id = secrets.token_urlsafe(24)
            prompt = (
                f"I need your approval to {description}.\n\n"
                f"Reply **yes:{bound_approval_id}** to proceed, or **no** to cancel."
            )
            extra["confirm_prompt"] = prompt
        elif contact_draft:
            bound_approval_id = secrets.token_urlsafe(24)
            prompt = _approval_prompt_text(
                impact, description, replaced_summary=replaced, approval_id=bound_approval_id
            )
            extra["confirm_prompt"] = prompt
        insert_kwargs = dict(
            tool=action_type,
            args=tool_args,
            description=description,
            impact=impact.value,
            chat_id=str(chat_id),
            user_id=uid,
            extra=extra,
            ttl_seconds=ttl_seconds,
        )
        if bound_approval_id is not None:
            insert_kwargs["approval_id"] = bound_approval_id
        approval_id = store.insert_pending(**insert_kwargs)
        self._record_approval_request(chat_id, approval_id)
        if action_type == "update_event":
            from hearth_nb.calendar_write import reserve_calendar_update_approval

            reserve_calendar_update_approval(
                approval_id,
                str(tool_args.get("event_id") or ""),
            )
        if action_type == "apple_reminders_add":
            from hearth_nb.apple_reminders_idempotency import reserve_apple_reminder_approval

            reserve_apple_reminder_approval(approval_id)
        if (
            _organize_binding(action_type)
            or action_type == "apple_reminders_add"
            or action_type in {APPLE_NOTES_WRITE_ACTION, PHOTO_LIST_ADD_ACTION, DECISION_MATRIX_SAVE_ACTION}
            or action_type in CALENDAR_APPROVAL_TOOLS
        ):
            final_prompt = _approval_prompt_text(
                impact, description, replaced_summary=replaced, approval_id=approval_id
            )
            store.update_extra(approval_id, {**extra, "confirm_prompt": final_prompt})
            return final_prompt
        return prompt

    def _pending_from_row(self, row: ApprovalRow) -> PendingAction:
        try:
            impact = ImpactTag(row.impact)
        except ValueError:
            impact = ImpactTag.OUTBOUND
        payload = dict(row.args)
        payload.update(row.extra)
        payload["impact"] = impact.value
        summary = row.description
        if row.tool == "schedule_page_watch":
            summary = approval_summary_for_gated_tool(row.tool, row.args)
            payload["confirm_prompt"] = _approval_prompt_text(impact, summary, replaced_summary=None)
        payload["summary"] = summary
        payload["action_id"] = row.id
        payload.setdefault("confirm_shown", False)
        payload.setdefault("confirm_delivered_at", "")
        payload.setdefault("confirm_prompt", "")
        if row.tool in BROWSER_APPROVAL_TOOLS:
            payload["confirm_prompt"] = self._browser_prompt(row.chat_id, impact, row.description, row.args, row.id)
        elif _organize_binding(row.tool):
            payload["confirm_prompt"] = _approval_prompt_text(
                impact, row.description, replaced_summary=None, approval_id=row.id
            )
        if row.extra.get("supersedes_action_id"):
            payload["supersedes_action_id"] = row.extra["supersedes_action_id"]
        return PendingAction(
            row.tool,
            impact,
            summary,
            payload,
            action_id=row.id,
            supersedes_action_id=str(row.extra.get("supersedes_action_id") or ""),
            confirm_shown=bool(row.extra.get("confirm_shown")),
            user_id=row.user_id,
        )

    def _executor_for(self, tool: str) -> ActionExecutor | None:
        if tool not in self._executors:
            return None
        if self._persisted:
            from hearth_nb.tools.registry import TOOL_IMPACT

            if tool in approvable_tool_names() or tool in PERSISTED_ONLY_APPROVAL_TOOLS:
                return self._executors[tool]
            if tool in TOOL_IMPACT or tool == "skill_enable" or tool.startswith("mcp_"):
                return self._executors[tool]
            return None
        return self._executors[tool]

    def _run_executor(self, row: ApprovalRow) -> str:
        executor = self._executor_for(row.tool)
        if executor is None:
            self._store.mark_executed(row.id, "")  # type: ignore[union-attr]
            raise RuntimeError(f"No executor for {row.tool!r}")
        args = dict(row.args)
        args["_hearth_chat_id"] = row.chat_id
        args["impact"] = row.impact
        args["summary"] = row.description
        args["action_id"] = row.id
        mint_payload = {**row.args, **row.extra, "action_id": row.id}
        try:
            mint_token = _enter_send_delivery_mint_for_tool(
                row.tool, mint_payload, chat_id=row.chat_id, approval_id=row.id
            )
        except ValueError:
            if row.tool != "send_outbound_message" or not row.args.get("contact_draft_name"):
                raise
            outcome = "The approved draft changed. I did not send anything."
            self._store.mark_executed(row.id, outcome)  # type: ignore[union-attr]
            return outcome
        try:
            outcome = executor(args)
        except Exception:
            self._store.mark_executed(row.id, "")  # type: ignore[union-attr]
            raise
        finally:
            _reset_send_delivery_mint(mint_token)
        if not self._store.mark_executed(row.id, outcome):  # type: ignore[union-attr]
            stored = self._store.get_by_id(row.id)  # type: ignore[union-attr]
            if stored and stored.outcome_message is not None:
                return stored.outcome_message
        return outcome

    def _claim_for_execution(
        self, approval_id: str, *, chat_id: str, user_id: str
    ) -> tuple[ClaimKind, ApprovalRow | None]:
        return self.store.claim_for_execution(
            approval_id,
            chat_id=chat_id,
            user_id=user_id,
            send_executor_available=self._executor_for("send_outbound_message") is not None,
        )

    def handle_password_read_reply(
        self, chat_id: str, approval_id: str, text: str, *, user_id: str
    ) -> str:
        """Resolve a reply from a verified sender on the internal password bridge."""
        store = self._approval_store_for(PASSWORD_READ_ACTION)
        row = store.get_by_id(approval_id) if store is not None else None
        if (
            store is None or row is None or row.tool != PASSWORD_READ_ACTION
            or row.chat_id != str(chat_id) or not user_id or row.user_id != str(user_id)
        ):
            return _FORGED_MESSAGE

        text = text.strip()
        if text in {"no", f"no:{approval_id}"}:
            kind, _ = store.claim_for_deny(approval_id, chat_id=chat_id, user_id=user_id)
            if kind in {"ok", "replay"}:
                return "Cancelled. The password manager was not contacted."
            return _EXPIRED_MESSAGE if kind == "expired" else _FORGED_MESSAGE

        if row.status == ApprovalStatus.PENDING.value and (
            text != f"yes:{approval_id}" or not row.extra.get("confirm_delivered_at")
        ):
            return _shortcut_confirm_reply(self._pending_from_row(row))
        if text != f"yes:{approval_id}" or self._executor_for(PASSWORD_READ_ACTION) is None:
            return _FORGED_MESSAGE

        def execute() -> str:
            kind, claimed = store.claim_for_execution(
                approval_id, chat_id=chat_id, user_id=user_id, password_reply=True
            )
            return self._handle_claim_execute(kind, claimed)

        return self._with_persisted_store(store, execute) or _FORGED_MESSAGE

    def execute_approved_row(self, row: ApprovalRow) -> str:
        if row.status == ApprovalStatus.EXECUTED.value and row.outcome_message is not None:
            return row.outcome_message
        pending = self._pending_from_row(row)
        blocked = self._confirm_delivery_block_reply(
            pending,
            user_id=row.user_id,
            chat_id=row.chat_id,
            approval_chat_id=row.chat_id,
        )
        if blocked is not None and row.status == ApprovalStatus.PENDING.value:
            return blocked
        kind, claimed = self._claim_for_execution(
            row.id,
            chat_id=row.chat_id,
            user_id=row.user_id,
        )
        if kind == "replay" and claimed and claimed.outcome_message is not None:
            return claimed.outcome_message
        if kind == "send_unavailable":
            return self._handle_claim_execute(kind, claimed)
        if kind != "ok" or claimed is None:
            raise RuntimeError("execute_approved_row called without a claimable row")
        return self._run_executor(claimed)

    def execute_approved(
        self, chat_id: str, *, user_id: str | None = None, expected_approval_id: str | None = None
    ) -> str:
        pending = self.get_pending(chat_id)
        if expected_approval_id is not None and (
            pending is None or pending.action_id != expected_approval_id
        ):
            return _FORGED_MESSAGE
        uid = str(user_id or current_approval_user_id(chat_id))
        if pending is not None and pending.action_type not in PERSISTED_ONLY_APPROVAL_TOOLS:
            blocked = self._confirm_delivery_block_reply(
                pending, user_id=uid, chat_id=str(chat_id)
            )
            if blocked is not None:
                return blocked
        if pending is not None and _side_store_binding(pending.action_type):
            store = self._approval_store_for(pending.action_type)
            if store is None:
                raise RuntimeError("side-store approval store is not available")

            checked = pending

            def _run() -> str:
                if checked.action_type in PERSISTED_ONLY_APPROVAL_TOOLS:
                    return self._handle_bound_reply(chat_id, checked, "yes", user_id=uid)
                return self._claim_pending(chat_id, checked, user_id=uid)

            return self._with_persisted_store(store, _run)
        if not self._persisted:
            if pending is None:
                raise RuntimeError("No pending approval to execute")
            assert self._memory is not None
            # Compare-and-claim: only the approval that passed the checks above may run.
            # A replacement written since then stays pending.
            claimed = self._memory.claim_pending_approval(
                chat_id, pending.action_type, pending.payload
            )
            if claimed is None:
                if expected_approval_id is not None and pending.action_type != "send_outbound_message":
                    return _FORGED_MESSAGE
                current = self.get_pending(chat_id)
                return _shortcut_confirm_reply(current) if current else _FORGED_MESSAGE
            action_type, payload = claimed
            ex = self._executors.get(action_type)
            if ex is None:
                raise RuntimeError(f"No executor for {action_type!r}")
            mint_token = _enter_send_delivery_mint_for_tool(
                action_type,
                payload,
                chat_id=chat_id,
                approval_id=pending.action_id or chat_id,
            )
            try:
                return ex(payload)
            finally:
                _reset_send_delivery_mint(mint_token)
        if pending is None:
            return self._handle_claim_execute("gone", None)
        uid = str(user_id or current_approval_user_id(chat_id))
        return self._claim_pending(chat_id, pending, user_id=uid)

    def _handle_claim_execute(self, kind: ClaimKind, row: ApprovalRow | None) -> str:
        if kind == "expired":
            return _EXPIRED_MESSAGE
        if kind == "send_unavailable":
            if row is not None and row.args.get("contact_draft_name"):
                from hearth_nb.tools.outbound_send import format_tool_args_for_approval

                draft = format_tool_args_for_approval(row.args)
                return f"Sending is unavailable. You can copy this draft:\n{draft}"
            return "I can't complete this send right now. I did not send anything."
        if kind == "forged":
            return _FORGED_MESSAGE
        if kind == "gone":
            return _FORGED_MESSAGE
        if kind == "in_flight":
            if row and row.outcome_message:
                return row.outcome_message
            return _IN_FLIGHT_MESSAGE
        if kind == "replay" and row and row.outcome_message is not None:
            return row.outcome_message
        if kind != "ok" or row is None:
            raise RuntimeError("No pending approval to execute")
        return self._run_executor(row)

    def cancel_contact_draft(self, chat_id: str, approval_id: str, user_id: str) -> bool:
        store = self._approval_store_for("send_outbound_message")
        row = store.get_by_id(approval_id) if store is not None else None
        if row is None or row.tool != "send_outbound_message" or not row.args.get("contact_draft_name"):
            return False
        assert store is not None
        kind, _ = store.claim_for_deny(approval_id, chat_id=chat_id, user_id=user_id, expire_pending=False)
        return kind == "ok"

    def clear(self, chat_id: str) -> None:
        if self._organize_store is not None:
            row = self._organize_store.get_pending_for_chat(str(chat_id))
            if row is not None and _side_store_binding(row.tool):
                self._organize_store.claim_for_deny(
                    row.id,
                    chat_id=row.chat_id,
                    user_id=row.user_id,
                )
                return
        if not self._persisted:
            if self._memory is not None:
                self._memory.clear_pending_approval(chat_id)
            return
        if self._store is None:
            return
        pending = self._store.get_pending_for_chat(str(chat_id))
        if pending is None:
            return
        self._store.claim_for_deny(  # type: ignore[union-attr]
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
        expected_approval_id: str | None = None,
        telegram_message_ids: tuple[int | None, int | None] | None = None,
        telegram_callback: bool = False,
    ) -> str | Awaitable[str] | None:
        actor = str(user_id) if user_id is not None else _APPROVAL_USER_ID.get()
        pending = self._pending_for_user(chat_id, actor)
        message_id, reply_to = telegram_message_ids or (None, None)
        browser_id = self.browser_reply_id(chat_id, text, pending, reply_to)
        if telegram_callback and not browser_id and _TELEGRAM_CALLBACK_PROOF.get() is not None:
            return _FORGED_MESSAGE
        if browser_id and not nb_browser_actions_enabled():
            return "TOOL_ERROR: Browser actions are disabled. No action was run."
        if browser_id and reply_to is not None and (pending is None or browser_id != pending.action_id):
            expected_approval_id = browser_id
        decision = parse_bound_confirmation(text)
        if (pending and pending.action_type == ROUTINE_CHANGE_ACTION
                and decision and decision[0] and not re.fullmatch(r"\s*yes(?:\s*:[\w-]+)?\s*[.!]?\s*", text, re.I)):
            return _shortcut_confirm_reply(pending)
        store = self._organize_store
        cancel_id = (decision[1] or expected_approval_id) if decision and not decision[0] else None
        if store is not None and not browser_id and cancel_id and (pending is None or cancel_id != pending.action_id):
            row = store.get_by_id(cancel_id)
            if (row is not None and row.tool == APPLE_NOTES_WRITE_ACTION
                    and row.chat_id == str(chat_id) and row.status != ApprovalStatus.PENDING.value):
                uid = str(user_id or current_approval_user_id(chat_id))
                return self._with_persisted_store(store, lambda: self._deny_row(row, user_id=uid))
        if expected_approval_id is not None and (
            not expected_approval_id or pending is None or pending.action_id != expected_approval_id
        ):
            row = self._approval_row_by_id(expected_approval_id) if pending is None else None
            if row and row.tool == APPLE_NOTES_WRITE_ACTION and row.chat_id == str(chat_id):
                if decision is None:
                    return None
                if decision[1] == row.id:
                    return self.handle_user_reply(chat_id, text, user_id=user_id)
            if pending is not None and pending.action_type in BROWSER_APPROVAL_TOOLS:
                return f"That browser approval changed. Review the current request and reply yes:{pending.action_id}."
            return _APPROVAL_CHANGED_MESSAGE
        if browser_id:
            from hearth_nb.send_turn import in_media_caption_turn

            if not user_id or user_id == "None" or in_media_caption_turn():
                return "Browser approval requires a text reply from the requesting sender."
            store = self._organize_store
            assert store is not None
            decision = parse_bound_confirmation(text)
            approved, bound_id = decision or (False, None)
            if telegram_callback:
                verified = (type(message_id) is int and message_id > 0
                            and telegram_message_ids == (message_id, message_id) and bound_id == browser_id
                            and _TELEGRAM_CALLBACK_PROOF.get() == (str(chat_id), str(user_id), message_id, browser_id))
                if not verified:
                    return _FORGED_MESSAGE
            else:
                verified = (type(message_id) is int and message_id > 0
                            and telegram_message_ids == _TELEGRAM_REPLY_IDS.get() and str(user_id) == _APPROVAL_USER_ID.get())
            if (decision is None and not verified) or (bound_id and bound_id != browser_id):
                return _shortcut_confirm_reply(pending) if pending else _FORGED_MESSAGE
            if telegram_callback:
                row = store.get_by_id(browser_id)
                if row and row.status == ApprovalStatus.PENDING.value and approval_deadline_elapsed(row):
                    return BROWSER_APPROVAL_EXPIRED
            if approved:
                if not verified:
                    return "Browser approval requires a text reply from the requesting sender through Telegram."
                from hearth_nb.browser.actions import execute_claimed_action
                claim = store.claim_browser(
                    browser_id, str(chat_id), str(user_id), bound=bound_id is not None,
                    message_id=message_id, reply_to_message_id=reply_to, expire_pending=not telegram_callback,
                )
                return execute_claimed_action(store, browser_id, (str(chat_id), str(user_id)), claim) if isinstance(claim, dict) else claim
            if decision and reply_to is not None and (pending is None or reply_to not in pending.payload.get("send_confirm_message_ids", ())):
                return _FORGED_MESSAGE
            kind, row = store.claim_for_deny(
                browser_id, chat_id=chat_id, user_id=user_id, expire_pending=not telegram_callback,
            )
            if telegram_callback and kind == "expired":
                return BROWSER_APPROVAL_EXPIRED
            return _BROWSER_CANCELLED_MESSAGE if kind == "ok" and row else _FORGED_MESSAGE
        if reply_to is not None and pending and pending.action_type != "send_outbound_message" and parse_bound_confirmation(text) is not None:
            if (
                reply_to not in pending.payload.get("send_confirm_message_ids", ())
                and str(reply_to) != str(pending.payload.get("confirm_message_id"))
                and not (
                    not telegram_callback
                    and telegram_message_ids == _TELEGRAM_REPLY_IDS.get()
                    and str(user_id) == _APPROVAL_USER_ID.get()
                    and _matches_calendar_typed_reply(pending, text, reply_to)
                )
            ):
                return _APPROVAL_CHANGED_MESSAGE
        if (
            telegram_message_ids is not None
            and pending is not None
            and pending.action_type == "send_outbound_message"
        ):
            from hearth_nb.send_turn import stale_send_confirm_reask

            message_id, reply_to_message_id = telegram_message_ids
            reask = stale_send_confirm_reask(
                user_text=text,
                pending=pending,
                message_id=message_id,
                reply_to_message_id=reply_to_message_id,
                is_callback=telegram_callback,
            )
            if reask is not None:
                return reask
        if (
            not self._persisted
            and pending is not None
            and pending.action_type in CALENDAR_APPROVAL_TOOLS
            and parse_confirmation(text) is True
        ):
            return self.execute_approved(
                chat_id, user_id=user_id, expected_approval_id=pending.action_id
            )
        if (
            pending is not None
            and pending.action_type == "send_outbound_message"
            and pending.payload.get("contact_draft_name")
        ):
            from hearth_nb.send.contact_draft import contains_contact_draft_request
            from hearth_nb.send_turn import MSG_SEND_EDIT_DENIED, in_media_caption_turn

            if not in_media_caption_turn() and contains_contact_draft_request(text):
                if not user_id or not acting_user_may_change_pending_send(pending, user_id):
                    return MSG_SEND_EDIT_DENIED
                if self.cancel_contact_draft(chat_id, pending.action_id, user_id):
                    return None  # Continue to the draft handler after invalidating the old approval.
                return _APPROVAL_CHANGED_MESSAGE
        if pending is not None and _side_store_binding(pending.action_type):
            store = self._approval_store_for(pending.action_type)
            if store is None:
                if _organize_binding(pending.action_type):
                    return (
                        "I can't run that organize plan without a valid approval. "
                        "I did not move any files."
                    )
                from hearth_nb.tools.shortcuts import MSG_APPROVALS_STORE_UNAVAILABLE

                return MSG_APPROVALS_STORE_UNAVAILABLE
            return self._with_persisted_store(
                store,
                lambda: self._persisted_handle_user_reply(chat_id, pending, text, user_id=user_id),
            )
        if not self._persisted:
            if pending is None and self._organize_store is not None:
                parsed = parse_bound_confirmation(text)
                if parsed is not None and parsed[1] is not None:
                    row = self._organize_store.get_by_id(parsed[1])
                    if row is not None and row.tool in {APPLE_NOTES_WRITE_ACTION, DECISION_MATRIX_SAVE_ACTION}:
                        return self._with_persisted_store(
                            self._organize_store, lambda: self._persisted_handle_user_reply(chat_id, None, text, user_id=user_id),
                        )
                    if row is not None and row.tool == "send_outbound_message":
                        return _FORGED_MESSAGE
            return self._legacy_handle_user_reply(chat_id, pending, text, user_id=user_id)
        return self._persisted_handle_user_reply(chat_id, pending, text, user_id=user_id)

    def browser_reply_id(self, chat_id: str, text: str, pending: PendingAction | None, reply_to: int | None = None) -> str | None:
        store = self._organize_store
        if store is None:
            return None
        decision = parse_bound_confirmation(text)
        if decision and reply_to is not None:
            target = store.browser_confirmation_id(chat_id, reply_to)
            if target:
                return target
            if pending and pending.action_type in BROWSER_APPROVAL_TOOLS:
                return pending.action_id
            if pending is None or (reply_to not in pending.payload.get("send_confirm_message_ids", ())
                                   and str(reply_to) != str(pending.payload.get("confirm_message_id"))
                                   and not _matches_calendar_typed_reply(pending, text, reply_to)):
                return store.browser_confirmation_id(chat_id, None, replaced=True)
        if decision and decision[1]:
            row = store.get_by_id(decision[1])
            if row and row.tool in BROWSER_APPROVAL_TOOLS:
                return row.id
            return None
        if pending and pending.action_type in BROWSER_APPROVAL_TOOLS:
            return pending.action_id
        return store.browser_confirmation_id(chat_id, None) if pending is None and decision == (True, None) else None

    def _with_persisted_store(self, store: ApprovalsStore, fn: Callable[[], str | None]) -> str | None:
        if self._persisted and self._store is store:
            return fn()
        token = self._active_side_store.set(store)
        try:
            return fn()
        finally:
            self._active_side_store.reset(token)

    def _legacy_handle_user_reply(
        self, chat_id: str, pending: PendingAction | None, text: str, *, user_id: str | None
    ) -> str | None:
        uid = str(user_id or current_approval_user_id(chat_id))
        if pending is None:
            return None
        if not _legacy_bound_reply(pending.action_type):
            return self._legacy_handle_plain_reply(chat_id, pending, text, user_id=uid)
        parsed = parse_bound_confirmation(text)
        if parsed is None:
            return (
                f"I still need an explicit yes or no before I ({pending.impact.value}): "
                f"{pending.summary}\n\nReply **yes** to proceed, or **no** to cancel."
            )
        approved, bound_id = parsed
        if bound_id is not None and bound_id != pending.action_id:
            return _stale_approval_reply(pending)
        if approved and bound_id is None and _organize_binding(pending.action_type):
            return (
                f"I still need an explicit yes or no with this plan id before I "
                f"({pending.impact.value}): {pending.summary}\n\n"
                f"Reply **yes:{pending.action_id}** to proceed, or **no** to cancel."
            )
        if not approved:
            return self._legacy_deny_pending(chat_id, pending)
        return self.execute_approved(chat_id, user_id=uid, expected_approval_id=pending.action_id)

    def _legacy_handle_plain_reply(
        self, chat_id: str, pending: PendingAction, text: str, *, user_id: str
    ) -> str:
        from hearth_nb.send_turn import (
            MSG_SEND_APPROVAL_OWNER_ONLY,
            parse_send_outbound_confirmation,
        )

        send = pending.action_type == "send_outbound_message"
        decision = parse_send_outbound_confirmation(text) if send else parse_confirmation(text)
        if decision is True:
            if send and not acting_user_may_change_pending_send(pending, user_id):
                return MSG_SEND_APPROVAL_OWNER_ONLY
            return self.execute_approved(
                chat_id, user_id=user_id, expected_approval_id=pending.action_id
            )
        if decision is False:
            return self._legacy_deny_pending(chat_id, pending)
        return (
            f"I still need an explicit yes or no before I ({pending.impact.value}): "
            f"{pending.summary}\n\nReply **yes** to proceed, or **no** to cancel."
        )

    def _legacy_deny_pending(self, chat_id: str, pending: PendingAction) -> str:
        self.clear(chat_id)
        from hearth_nb.approval_outcome_reply import (
            approval_denied_reply_for_action,
            denied_reply_enabled,
        )
        from hearth_nb.apple_reminders_idempotency import abandon_apple_reminder_approval
        from hearth_nb.calendar_write import abandon_calendar_approval_reservation

        abandon_calendar_approval_reservation(pending.action_type, pending.action_id)
        if pending.action_type == "apple_reminders_add":
            abandon_apple_reminder_approval(pending.action_id)

        if denied_reply_enabled():
            return approval_denied_reply_for_action(pending.action_type)
        return f"Cancelled. I did **not** run: {pending.summary}"

    def _persisted_handle_user_reply(
        self,
        chat_id: str,
        pending: PendingAction | None,
        text: str,
        *,
        user_id: str | None,
    ) -> str | None:
        uid = str(user_id or current_approval_user_id(chat_id))
        parsed = parse_bound_confirmation(text)
        if parsed is not None and parsed[1] is not None:
            if self._store is None:
                return _FORGED_MESSAGE
            return self._handle_direct_bound_id(
                chat_id,
                pending,
                approved=parsed[0],
                approval_id=parsed[1],
                user_id=uid,
            )
        if pending is None:
            return None
        if uses_bound_approval_id(pending.action_type):
            return self._handle_bound_reply(chat_id, pending, text, user_id=uid)
        return self._handle_plain_reply(chat_id, pending, text, user_id=uid)

    def _handle_direct_bound_id(
        self,
        chat_id: str,
        pending: PendingAction | None,
        *,
        approved: bool,
        approval_id: str,
        user_id: str,
    ) -> str:
        if pending is not None and approval_id != pending.action_id:
            return _stale_approval_reply(pending)
        row = self._store.get_by_id(approval_id)  # type: ignore[union-attr]
        if row is None or row.tool == PASSWORD_READ_ACTION:
            return _FORGED_MESSAGE
        if approved and (row.extra.get("photo_save") or row.tool == PHOTO_LIST_ADD_ACTION):
            from hearth_nb.photos.save import photo_save_enabled

            if not photo_save_enabled() or _TELEGRAM_VOICE_REPLY.get():
                return _FORGED_MESSAGE
        if row.tool == APPLE_NOTES_WRITE_ACTION and approved and _TELEGRAM_VOICE_REPLY.get():
            return "Type your reply or tap the approval button to confirm Apple Notes changes."
        if not approved:
            if pending is not None and approval_id == pending.action_id:
                return self._deny_row(row, user_id=user_id)
            return _stale_approval_reply(pending) if pending else _FORGED_MESSAGE
        subject = pending if pending is not None else self._pending_from_row(row)
        if row.status == ApprovalStatus.PENDING.value:
            if approval_deadline_elapsed(row):
                kind, _ = self._claim_for_execution(
                    approval_id,
                    chat_id=str(chat_id),
                    user_id=user_id,
                )
                if kind == "expired":
                    return _EXPIRED_MESSAGE
        blocked = self._confirm_delivery_block_reply(
            subject,
            user_id=user_id,
            chat_id=str(chat_id),
            approval_chat_id=row.chat_id,
        )
        if blocked is not None and row.status == ApprovalStatus.PENDING.value:
            return blocked
        kind, claimed = self._claim_for_execution(
            approval_id,
            chat_id=str(chat_id),
            user_id=user_id,
        )
        if kind == "gone":
            return _APPROVAL_CHANGED_MESSAGE if pending is not None else _FORGED_MESSAGE
        return self._handle_claim_execute(kind, claimed)

    def _handle_bound_reply(
        self,
        chat_id: str,
        pending: PendingAction,
        text: str,
        *,
        user_id: str,
    ) -> str:
        if pending.action_type == PASSWORD_READ_ACTION:
            return _FORGED_MESSAGE
        if pending.payload.get("photo_save") and parse_confirmation(text) is not False:
            return _shortcut_confirm_reply(pending)
        if pending.action_type == "send_outbound_message":
            from hearth_nb.send_turn import parse_send_outbound_confirmation

            if parse_send_outbound_confirmation(text) is None and parse_confirmation(text) is not None:
                from hearth_nb.approval_prompt import format_gate_approval_prompt

                return format_gate_approval_prompt(pending)
        parsed = parse_bound_confirmation(text)
        contact_draft = pending.action_type == "send_outbound_message" and pending.payload.get("contact_draft_name")
        if contact_draft and (parsed is None or parsed == (True, None)):
            return _shortcut_confirm_reply(pending)
        if parsed is None:
            return (
                f"I still need an explicit yes or no before I ({pending.impact.value}): "
                f"{pending.summary}\n\nReply **yes** to proceed, or **no** to cancel."
            )
        approved, bound_id = parsed
        if bound_id is not None:
            row = self._store.get_by_id(bound_id)  # type: ignore[union-attr]
            if row is None or row.id != pending.action_id:
                if row and row.id != pending.action_id:
                    return _stale_approval_reply(pending)
                return _FORGED_MESSAGE
            if not approved:
                return self._deny_row(row, user_id=user_id)
            if row.status == ApprovalStatus.PENDING.value:
                if approval_deadline_elapsed(row):
                    kind, _ = self._claim_for_execution(
                        bound_id,
                        chat_id=str(chat_id),
                        user_id=user_id,
                    )
                    if kind == "expired":
                        return _EXPIRED_MESSAGE
            blocked = self._confirm_delivery_block_reply(
                pending, user_id=user_id, chat_id=str(chat_id)
            )
            if blocked is not None and row.status == ApprovalStatus.PENDING.value:
                return blocked
            kind, claimed = self._claim_for_execution(
                bound_id,
                chat_id=str(chat_id),
                user_id=user_id,
            )
            if kind == "gone":
                return _APPROVAL_CHANGED_MESSAGE
            return self._handle_claim_execute(kind, claimed)

        if not approved:
            return self._deny_pending(chat_id, pending, user_id=user_id)
        if (
            self._memory is not None
            and pending.action_type == "send_outbound_message"
            and not acting_user_may_change_pending_send(pending, user_id)
        ):
            from hearth_nb.send_turn import MSG_SEND_APPROVAL_OWNER_ONLY

            return MSG_SEND_APPROVAL_OWNER_ONLY
        if pending.action_type in {APPLE_NOTES_WRITE_ACTION, PHOTO_LIST_ADD_ACTION}:
            return _shortcut_confirm_reply(pending)
        if bound_id is None and _organize_binding(pending.action_type):
            return (
                f"I still need an explicit yes or no with this plan id before I "
                f"({pending.impact.value}): {pending.summary}\n\n"
                f"Reply **yes:{pending.action_id}** to proceed, or **no** to cancel."
            )
        row = self._store.get_by_id(pending.action_id)  # type: ignore[union-attr]
        if row is not None and row.status == ApprovalStatus.PENDING.value:
            if approval_deadline_elapsed(row):
                kind, _ = self._claim_for_execution(
                    pending.action_id,
                    chat_id=str(chat_id),
                    user_id=user_id,
                )
                if kind == "expired":
                    return _EXPIRED_MESSAGE
        blocked = self._confirm_delivery_block_reply(
            pending, user_id=user_id, chat_id=str(chat_id)
        )
        if blocked is not None:
            return blocked
        return self._claim_pending(chat_id, pending, user_id=user_id)

    def _claim_pending(self, chat_id: str, pending: PendingAction, *, user_id: str) -> str:
        """Claim exactly the approval that passed the delivery check, never the latest row."""
        kind, row = self._claim_for_execution(
            pending.action_id, chat_id=str(chat_id), user_id=user_id
        )
        if kind == "gone":
            if self._memory is not None and pending.action_type == "send_outbound_message":
                current = self.get_pending(chat_id)
                if (
                    current is not None
                    and current.action_type == pending.action_type
                    and current.user_id == user_id
                ):
                    return _shortcut_confirm_reply(current)
            return _APPROVAL_CHANGED_MESSAGE
        return self._handle_claim_execute(kind, row)

    def _handle_plain_reply(
        self,
        chat_id: str,
        pending: PendingAction,
        text: str,
        *,
        user_id: str,
    ) -> str:
        from hearth_nb.send_turn import MSG_SEND_APPROVAL_OWNER_ONLY

        if pending.action_type == "send_outbound_message":
            from hearth_nb.send_turn import parse_send_outbound_confirmation

            decision = parse_send_outbound_confirmation(text)
        else:
            decision = parse_confirmation(text)
        if decision is True:
            if (
                pending.action_type == "send_outbound_message"
                and not acting_user_may_change_pending_send(pending, user_id)
            ):
                return MSG_SEND_APPROVAL_OWNER_ONLY
            blocked = self._confirm_delivery_block_reply(
                pending, user_id=user_id, chat_id=str(chat_id)
            )
            if blocked is not None:
                return blocked
            return self._claim_pending(chat_id, pending, user_id=user_id)
        if decision is False:
            return self._deny_pending(chat_id, pending, user_id=user_id)
        return (
            f"I still need an explicit yes or no before I ({pending.impact.value}): "
            f"{pending.summary}\n\nReply **yes** to proceed, or **no** to cancel."
        )

    def _deny_row(self, row: ApprovalRow, *, user_id: str) -> str:
        kind, denied = self._store.claim_for_deny(  # type: ignore[union-attr]
            row.id,
            chat_id=row.chat_id,
            user_id=user_id,
        )
        if kind == "expired":
            return _EXPIRED_MESSAGE
        if kind == "gone" and denied is not None and row.tool == APPLE_NOTES_WRITE_ACTION:
            return denied.outcome_message or (_IN_FLIGHT_MESSAGE if denied.status == ApprovalStatus.APPROVED else _APPROVAL_CHANGED_MESSAGE)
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
        kind, row = self._store.claim_for_deny(  # type: ignore[union-attr]
            pending.action_id,
            chat_id=str(chat_id),
            user_id=user_id,
        )
        if kind == "expired":
            return _EXPIRED_MESSAGE
        if kind == "gone" and row is not None and pending.action_type == APPLE_NOTES_WRITE_ACTION:
            return row.outcome_message or (_IN_FLIGHT_MESSAGE if row.status == ApprovalStatus.APPROVED else _APPROVAL_CHANGED_MESSAGE)
        if kind == "forged":
            return _FORGED_MESSAGE
        return self._denied_copy(pending)

    def _denied_copy(self, pending: PendingAction) -> str:
        from hearth_nb.approval_outcome_reply import (
            approval_denied_reply_for_action,
            denied_reply_enabled,
        )
        from hearth_nb.apple_reminders_idempotency import abandon_apple_reminder_approval
        from hearth_nb.calendar_write import abandon_calendar_approval_reservation

        abandon_calendar_approval_reservation(pending.action_type, pending.action_id)
        if pending.action_type == "apple_reminders_add":
            abandon_apple_reminder_approval(pending.action_id)
        if pending.action_type == APPLE_NOTES_WRITE_ACTION:
            return "Cancelled. Apple Notes was left unchanged."

        if denied_reply_enabled():
            return approval_denied_reply_for_action(pending.action_type)
        return f"Cancelled. I did **not** run: {pending.summary}"
