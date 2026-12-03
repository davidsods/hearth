"""Confirmation gate for high-impact actions (destructive | outbound | spend)."""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any

from hearth_daemon.memory import MemoryStore

logger = logging.getLogger(__name__)


class ImpactTag(str, Enum):
    """Tags for tools that must pause and ask before running."""

    DESTRUCTIVE = "destructive"
    OUTBOUND = "outbound"
    SPEND = "spend"
    BEHAVIOR = "behavior"


YES_PATTERNS = re.compile(
    r"^\s*(y|yes|yeah|yep|approve|confirm|ok|okay|do\s+it|go\s+ahead|please\s+send)\s*[.!?]?\s*$",
    re.IGNORECASE,
)
NO_PATTERNS = re.compile(
    r"^\s*(n|no|nope|cancel|deny|stop|don't|do\s+not|never\s+mind|nevermind)\s*[.!?]?\s*$",
    re.IGNORECASE,
)


def parse_confirmation(text: str) -> bool | None:
    """Return True for explicit yes, False for explicit no, None if unclear."""
    stripped = text.strip()
    if YES_PATTERNS.match(stripped):
        return True
    if NO_PATTERNS.match(stripped):
        return False
    return None


@dataclass(frozen=True)
class PendingAction:
    """A high-impact action waiting for an explicit yes in chat."""

    action_type: str
    impact: ImpactTag
    summary: str
    payload: dict[str, Any]


# Executors registered by action_type → callable(payload) -> str result
ActionExecutor = Callable[[dict[str, Any]], str]
AsyncActionExecutor = Callable[[dict[str, Any]], Awaitable[str]]


class ApprovalRequired(Exception):
    """Raised (or returned as a sentinel) when a gated tool needs user yes."""

    def __init__(self, action: PendingAction, prompt: str) -> None:
        super().__init__(prompt)
        self.action = action
        self.prompt = prompt


class ApprovalGate:
    """
    Gate for tools tagged destructive | outbound | spend.

    Flow:
    1. Tool calls ``request_or_raise`` → stores pending approval and returns a chat prompt.
    2. Next user message is checked with ``handle_user_reply``.
    3. Explicit yes → executor runs; no / unclear → cancel or remind (never auto-run).
    """

    def __init__(self, memory: MemoryStore) -> None:
        self._memory = memory
        self._executors: dict[str, ActionExecutor] = {}
        self._async_executors: dict[str, AsyncActionExecutor] = {}

    def register_executor(self, action_type: str, executor: ActionExecutor) -> None:
        self._executors[action_type] = executor

    def register_async_executor(self, action_type: str, executor: AsyncActionExecutor) -> None:
        self._async_executors[action_type] = executor

    def has_pending(self, chat_id: str) -> bool:
        return self._memory.get_pending_approval(chat_id) is not None

    def get_pending(self, chat_id: str) -> PendingAction | None:
        raw = self._memory.get_pending_approval(chat_id)
        if raw is None:
            return None
        action_type, payload = raw
        impact_raw = str(payload.get("impact", ImpactTag.OUTBOUND.value))
        try:
            impact = ImpactTag(impact_raw)
        except ValueError:
            impact = ImpactTag.OUTBOUND
        summary = str(payload.get("summary", action_type))
        return PendingAction(
            action_type=action_type,
            impact=impact,
            summary=summary,
            payload=payload,
        )

    def request(
        self,
        chat_id: str,
        *,
        action_type: str,
        impact: ImpactTag,
        summary: str,
        payload: dict[str, Any] | None = None,
    ) -> str:
        """Park a high-impact action and return the confirmation prompt for chat."""
        body = dict(payload or {})
        body["impact"] = impact.value
        body["summary"] = summary
        self._memory.save_pending_approval(chat_id, action_type, body)
        logger.info(
            "Approval required chat_id=%s action=%s impact=%s",
            chat_id,
            action_type,
            impact.value,
        )
        return (
            f"I need your approval before I do this ({impact.value}):\n"
            f"{summary}\n\n"
            'Reply **yes** to proceed, or **no** to cancel.'
        )

    def clear(self, chat_id: str) -> None:
        self._memory.clear_pending_approval(chat_id)

    def execute_approved(self, chat_id: str) -> str:
        """Run the pending action after an explicit yes. Raises if nothing pending."""
        pending = self.get_pending(chat_id)
        if pending is None:
            raise RuntimeError("No pending approval to execute")
        if pending.action_type in self._async_executors:
            raise RuntimeError(
                f"Action {pending.action_type!r} requires async approval handling"
            )
        executor = self._executors.get(pending.action_type)
        if executor is None:
            self.clear(chat_id)
            raise RuntimeError(f"No executor registered for action_type={pending.action_type!r}")
        try:
            result = executor(pending.payload)
        finally:
            self.clear(chat_id)
        logger.info("Approved action executed chat_id=%s action=%s", chat_id, pending.action_type)
        return result

    async def execute_approved_async(self, chat_id: str) -> str:
        """Run pending action (sync or async executor)."""
        pending = self.get_pending(chat_id)
        if pending is None:
            raise RuntimeError("No pending approval to execute")
        async_executor = self._async_executors.get(pending.action_type)
        sync_executor = self._executors.get(pending.action_type)
        if async_executor is None and sync_executor is None:
            self.clear(chat_id)
            raise RuntimeError(f"No executor registered for action_type={pending.action_type!r}")
        try:
            if async_executor is not None:
                result = await async_executor(pending.payload)
            else:
                assert sync_executor is not None
                result = sync_executor(pending.payload)
        finally:
            self.clear(chat_id)
        logger.info("Approved action executed chat_id=%s action=%s", chat_id, pending.action_type)
        return result

    def deny(self, chat_id: str) -> str:
        pending = self.get_pending(chat_id)
        self.clear(chat_id)
        if pending is None:
            return "Nothing was pending."
        logger.info("Approval denied chat_id=%s action=%s", chat_id, pending.action_type)
        return f"Cancelled. I did **not** run: {pending.summary}"

    def handle_user_reply(self, chat_id: str, text: str) -> str | None:
        """
        If this chat has a pending high-impact action, interpret yes/no.

        Returns a reply string when the message was consumed as a confirmation
        decision (or a reminder). Returns None when there is no pending action.
        """
        pending = self.get_pending(chat_id)
        if pending is None:
            return None

        decision = parse_confirmation(text)
        if decision is True:
            if pending.action_type in self._async_executors:
                raise RuntimeError(
                    "use handle_user_reply_async for MCP and other async approvals"
                )
            return self.execute_approved(chat_id)
        if decision is False:
            return self.deny(chat_id)

        # Unclear — do not execute; remind the user.
        return (
            f"I still need an explicit yes or no before I ({pending.impact.value}): "
            f"{pending.summary}\n\n"
            'Reply **yes** to proceed, or **no** to cancel.'
        )

    async def handle_user_reply_async(self, chat_id: str, text: str) -> str | None:
        """Like handle_user_reply, but awaits async executors (MCP side effects)."""
        pending = self.get_pending(chat_id)
        if pending is None:
            return None

        decision = parse_confirmation(text)
        if decision is True:
            return await self.execute_approved_async(chat_id)
        if decision is False:
            return self.deny(chat_id)
        return (
            f"I still need an explicit yes or no before I ({pending.impact.value}): "
            f"{pending.summary}\n\n"
            'Reply **yes** to proceed, or **no** to cancel.'
        )


# --- Stub outbound send (M2: gate is real; delivery is a logged stub) ---

_SENT_LOG: list[dict[str, Any]] = []


def reset_outbound_stub_log() -> None:
    """Test helper: clear the in-memory outbound stub log."""
    _SENT_LOG.clear()


def outbound_stub_log() -> list[dict[str, Any]]:
    """Test helper: copy of stubbed outbound sends that actually executed."""
    return list(_SENT_LOG)


def execute_outbound_send(payload: dict[str, Any]) -> str:
    """Outbound send is disabled for beta — no stub delivery or fake confirmation."""
    recipient = str(payload.get("recipient", "")).strip()
    logger.info(
        "Outbound send blocked (beta; stub path disabled) recipient=%r",
        recipient,
    )
    who = f" to {recipient!r}" if recipient else ""
    return (
        "I cannot send messages to other people yet — nothing was sent"
        f"{who}."
    )


def register_default_executors(
    gate: ApprovalGate,
    *,
    skill_registry: object | None = None,
) -> None:
    """Wire built-in high-impact executors (M2 outbound + M3 email/calendar + M4 skills)."""
    from hearth_daemon.tools.calendar_adapter import execute_calendar_create
    from hearth_daemon.tools.email_adapter import execute_email_send

    # outbound_send kept registered so pending rows fail closed; executor refuses stub send.
    gate.register_executor("outbound_send", execute_outbound_send)
    gate.register_executor("email_send", execute_email_send)
    gate.register_executor("calendar_create", execute_calendar_create)

    if skill_registry is not None:
        from hearth_daemon.skills.enable import make_skill_enable_executor
        from hearth_daemon.skills.registry import SkillRegistry

        if isinstance(skill_registry, SkillRegistry):
            gate.register_executor(
                "skill_enable",
                make_skill_enable_executor(skill_registry),
            )
