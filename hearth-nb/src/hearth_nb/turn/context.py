"""Mutable per-turn state shared across chat handlers."""

from __future__ import annotations

import contextvars
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from nanobot.agent.tools.registry import ToolRegistry
from nanobot.config.schema import Config
from nanobot.providers.openai_compat_provider import OpenAICompatProvider

from hearth_nb.approvals import ApprovalGate
from hearth_nb.document_memory import HearthDbStore
from hearth_nb.integrity_hook import TurnIntegrityState
from hearth_nb.preference_turn import PreferenceTurnSetup
from hearth_nb.thread_history import ThreadHistory
from hearth_nb.turn_policy import TurnRoute

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings
    from hearth_nb.tracing import TurnTrace
    from hearth_nb.tracing_hook import TracingHook


@dataclass
class TurnContext:
    user_text: str
    settings: HearthSettings
    config: Config
    chat_id: str
    trace_channel: str
    history: ThreadHistory | None
    turn_route: TurnRoute
    provider: OpenAICompatProvider | None
    registry: ToolRegistry
    approval_gate: ApprovalGate | None
    state: TurnIntegrityState
    prior_messages: list[tuple[str, str]] | None
    channel_deliveries: list[str] | None
    system_prompt: str | None
    model_user_text: str | None
    doc_view: Any | None
    file_context: str | None
    source_message_id: str | None
    reply_target_text: str | None
    user_id: str | None
    traced: TurnTrace | None = None
    tracing_hook: TracingHook | None = None
    user_message_for_model: str | None = None
    pref_setup: PreferenceTurnSetup | None = None
    mem_token: contextvars.Token[HearthDbStore | None] | None = None
    fetch_ctx: tuple[contextvars.Token[str], contextvars.Token[int]] | None = None
    loop_token: contextvars.Token[Any] | None = None
    saw_untrusted_history: bool = False
    handler_notes: dict[str, Any] = field(default_factory=dict)
    turn_torn_down: bool = False
    # Set only by a channel adapter that proved one first-hand typed message.
    prefetch_eligible: bool = False
    response_message_id: str | None = None
    reply_target_message_id: str | None = None
