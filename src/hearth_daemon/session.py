"""Per-chat turn orchestration: memory, approvals, then agent."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from pydantic_ai import Agent

from hearth_daemon.agent import AgentDeps, chat
from hearth_daemon.approvals import ApprovalGate
from hearth_daemon.config import Settings
from hearth_daemon.memory import MemoryStore
from hearth_daemon.skills.registry import SkillRegistry
from hearth_daemon.thread_history import (
    DEFAULT_THREAD_HISTORY_LIMIT,
    build_model_message_history,
)
from hearth_daemon.memory_turn import try_handle_memory_turn
from hearth_daemon.memory_turn import format_saved_line
from hearth_daemon.preference_reply import finalize_preference_turn_reply
from hearth_daemon.research_url_policy import urls_from_user_text
from hearth_daemon.reply_sanitize import sanitize_assistant_reply
from hearth_daemon.turn_policy import route_turn, user_message_preference_incomplete

logger = logging.getLogger(__name__)

_AGENT_TURN_FAILURE_REPLY = (
    "Sorry — I hit an error finishing that request. Your message was saved; "
    "check the daemon log or try again."
)
_AGENT_TURN_TIMEOUT_SEC = 60.0
_AGENT_TURN_TIMEOUT_REPLY = (
    "Sorry — that request took too long. Try a simpler question or try again."
)

# Lightweight preference capture so durable facts land even if the model
# forgets to call save_preference. Patterns are intentionally narrow.
_PREF_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"^\s*(?:please\s+)?remember(?:\s+that)?\s+i\s+prefer\s+(.+?)\s*$",
            re.IGNORECASE,
        ),
        "preference",
    ),
    (
        re.compile(
            r"^\s*(?:please\s+)?remember(?:\s+that)?\s+my\s+(.+?)\s+is\s+(.+?)\s*$",
            re.IGNORECASE,
        ),
        "keyed",
    ),
    (
        re.compile(
            r"^\s*my\s+preferred\s+name\s+is\s+(.+?)\s*$",
            re.IGNORECASE,
        ),
        "preferred_name",
    ),
]


def maybe_extract_preference(text: str) -> tuple[str, str] | None:
    """Return (key, value) if the user message clearly states a durable preference."""
    if user_message_preference_incomplete(text):
        return None
    stripped = text.strip()
    for pattern, kind in _PREF_PATTERNS:
        match = pattern.match(stripped)
        if not match:
            continue
        if kind == "preference":
            value = match.group(1).strip().rstrip(".")
            if not value:
                continue
            return "preference", value
        if kind == "keyed":
            key = match.group(1).strip().lower().replace(" ", "_")
            value = match.group(2).strip().rstrip(".")
            if not value:
                continue
            return key, value
        if kind == "preferred_name":
            value = match.group(1).strip().rstrip(".")
            if not value:
                continue
            return "preferred_name", value
    return None


@dataclass
class TurnResult:
    """Outcome of one inbound chat turn."""

    reply: str
    handled_as_approval: bool = False
    preference_saved: tuple[str, str] | None = None
    memory_saved: tuple[str, str] | None = None
    tools_invoked: list[str] = field(default_factory=list)


class ConversationService:
    """Wire memory + approval gate + agent for a single messaging channel."""

    def __init__(
        self,
        *,
        memory: MemoryStore,
        approvals: ApprovalGate,
        skills: SkillRegistry,
        agent: Agent[AgentDeps, str],
        settings: Settings,
        history_limit: int = DEFAULT_THREAD_HISTORY_LIMIT,
    ) -> None:
        self.memory = memory
        self.approvals = approvals
        self.skills = skills
        self.agent = agent
        self.settings = settings
        self.history_limit = history_limit

    async def handle_turn(
        self, chat_id: str, user_text: str, *, model_override: Any | None = None
    ) -> TurnResult:
        text = user_text.strip()
        if not text:
            return TurnResult(reply="")

        # 1) Confirmation gate consumes the turn when something high-impact is pending.
        if self.approvals.has_pending(chat_id):
            decision_reply = self.approvals.handle_user_reply(chat_id, text)
            assert decision_reply is not None
            self.memory.append_message(chat_id, "user", text)
            self.memory.append_message(chat_id, "assistant", decision_reply)
            return TurnResult(reply=decision_reply, handled_as_approval=True)

        user_msg = self.memory.append_message(chat_id, "user", text)

        # Deterministic preference capture (durable across restarts).
        preference_saved: tuple[str, str] | None = None
        extracted = maybe_extract_preference(text)
        if extracted is not None:
            key, value = extracted
            if value.strip():
                self.memory.set_preference(key, value, source="user")
                preference_saved = (key, value)
                logger.info(
                    "Stored preference via pattern key=%s chat_id=%s", key, chat_id
                )

        memory_saved: tuple[str, str] | None = None
        memory_outcome = try_handle_memory_turn(
            self.memory,
            chat_id=chat_id,
            user_text=text,
            last_user_message=user_msg,
            preference_saved_this_turn=preference_saved is not None,
        )
        if memory_outcome is not None and memory_outcome.skip_agent:
            self.memory.append_message(chat_id, "assistant", memory_outcome.reply)
            return TurnResult(
                reply=memory_outcome.reply,
                preference_saved=preference_saved,
                memory_saved=memory_outcome.memory_saved,
            )

        if memory_outcome is not None and memory_outcome.memory_saved is not None:
            memory_saved = memory_outcome.memory_saved

        turn_route = route_turn(text)

        # 3) Build short-term history (prior turns only), then run agent on this user turn.
        prior = self.memory.get_recent_messages(chat_id, limit=self.history_limit)
        prior_for_history = prior
        if (
            prior_for_history
            and prior_for_history[-1].role == "user"
            and prior_for_history[-1].content == text
        ):
            prior_for_history = prior_for_history[:-1]
        history = build_model_message_history(
            prior_for_history,
            tool_profile=turn_route.tool_profile,
            omit_history=turn_route.omit_model_history,
            limit=self.history_limit,
        )
        tools_invoked: list[str] = []
        memory_recall = self.memory.format_memory_recall_block(query_text=text)
        deps = AgentDeps(
            memory=self.memory,
            approvals=self.approvals,
            skills=self.skills,
            chat_id=str(chat_id),
            user_turn_text=text,
            tool_profile=turn_route.tool_profile,
            ollama_model=self.settings.ollama_model,
            tools_invoked=tools_invoked,
            allowed_research_urls=urls_from_user_text(text),
            memory_recall_block=memory_recall,
        )

        chat_task = asyncio.create_task(
            chat(
                self.agent,
                deps=deps,
                user_text=text,
                message_history=history,
                disable_tools=turn_route.disable_tools,
                model=model_override,
            )
        )
        try:
            reply = await asyncio.wait_for(chat_task, timeout=_AGENT_TURN_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            chat_task.cancel()
            try:
                await chat_task
            except asyncio.CancelledError:
                pass
            logger.warning(
                "Agent turn timed out after %.0fs (chat_id=%s)",
                _AGENT_TURN_TIMEOUT_SEC,
                chat_id,
            )
            reply = _AGENT_TURN_TIMEOUT_REPLY
        except Exception:
            logger.exception("Agent failed for chat_id=%s", chat_id)
            reply = _AGENT_TURN_FAILURE_REPLY

        if reply not in (_AGENT_TURN_FAILURE_REPLY, _AGENT_TURN_TIMEOUT_REPLY):
            reply = finalize_preference_turn_reply(
                text,
                reply,
                pattern_saved=preference_saved,
                tool_saved=deps.preference_saved_by_tool,
                save_preference_succeeded="save_preference" in tools_invoked,
            )
            reply = sanitize_assistant_reply(reply)
            if (
                memory_outcome is not None
                and memory_outcome.append_to_model_reply
                and memory_outcome.memory_saved is not None
            ):
                key, val = memory_outcome.memory_saved
                ack = format_saved_line(key, val)
                if ack.lower() not in reply.lower():
                    reply = f"{ack}\n\n{reply}"

        self.memory.append_message(chat_id, "assistant", reply or "")
        return TurnResult(
            reply=reply or "",
            preference_saved=preference_saved,
            memory_saved=memory_saved,
            tools_invoked=list(tools_invoked),
        )
