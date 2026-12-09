"""Handler protocol and result types for the chat turn pipeline."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from hearth_nb.turn.context import TurnContext


@dataclass
class HandlerResult:
    """Outcome of a handler that ends the turn (no fall-through)."""

    reply: str
    run_finalize_reply: bool = False
    already_finalized: bool = False
    early_reply_for_why: bool = False
    remember_history: bool = True
    remember_history_plain: bool = False
    carry_untrusted: bool = False
    record_why: bool = False
    finalize_fallback_document_store: bool = False
    close_provider: bool = True
    skip_turn_completion: bool = False
    tools_invoked: list[str] | None = None
    trace_user_message: str | None = None
    history_user_text: str | None = None
    reset_pref_memory: bool = False
    reset_fetch: bool = False
    reset_briefing: bool = False
    redact_send_history: bool = False


@runtime_checkable
class Handler(Protocol):
    @property
    def name(self) -> str: ...

    def match(self, ctx: TurnContext) -> bool: ...

    async def handle(self, ctx: TurnContext) -> HandlerResult | None: ...