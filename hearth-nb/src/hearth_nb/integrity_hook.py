"""Nanobot hooks: record tool results, buffer streams, verify in ``finalize_content``."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from nanobot.agent.hook import AgentHook, AgentHookContext
from nanobot.agent.tools.registry import ToolRegistry

from hearth_nb.claim_audit import audit_model_reply
from hearth_nb.action_verify import ToolResultRecord, classify_tool_result
from hearth_nb.browser.flags import nb_browser_enabled
from hearth_nb.browser.handoff import (
    CANNOT_PAY_REPLY,
    CUT_OFF_REPLY,
    SECRET_REQUEST_HANDOFF,
    may_be_soliciting,
    secret_request_step,
    wants_payment,
)
from hearth_nb.browser.runtime import browser_host_scope
from hearth_nb.reply_sanitize import sanitize_assistant_reply
from hearth_nb.research_url_policy import normalize_research_url
from hearth_nb.secret_redaction import redact_reply
from hearth_nb.turn_trace import update_turn
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.tools.registry import offered_tool_names


if TYPE_CHECKING:
    from hearth_nb.browser.evidence import PageObservation
    from hearth_nb.browser.scope import BrowserHostScope
    from hearth_nb.goals import GoalSaveTool


def _research_url_for_tool(name: str, params: Any) -> str:
    if name not in {"research_web_page", "browser_open"}:
        return ""
    raw = ""
    if isinstance(params, dict):
        raw = str(params.get("url") or "")
    elif isinstance(params, str):
        raw = params
    raw = raw.strip()
    if not raw:
        return ""
    try:
        return normalize_research_url(raw)
    except ValueError:
        return raw


def _secret_request_handoff(content: str | None, *, truncated: bool = False, browser_turn: bool = True) -> str:
    try:
        if not nb_browser_enabled():
            return ""
        if not browser_turn:
            return secret_request_step(content or "", browser_turn=False)
        if content and secret_request_step(content) != "":
            return SECRET_REQUEST_HANDOFF
        # A later continuation can turn a partial sentence into a solicitation, so a
        # cut-off reply is never delivered; say what happened unless it was asking.
        if truncated:
            return SECRET_REQUEST_HANDOFF if may_be_soliciting(content or "") else CUT_OFF_REPLY
    except Exception:
        # Guard errors can include model text. Never log the exception or the input.
        return SECRET_REQUEST_HANDOFF
    return ""


@dataclass
class TurnIntegrityState:
    user_text: str
    tool_results: list[ToolResultRecord] = field(default_factory=list)
    stream_deltas: list[str] = field(default_factory=list)
    finalize_calls: int = 0
    finalized: bool = False
    memory: Any | None = None
    pattern_saved: tuple[str, str] | None = None
    page_observations: list[PageObservation] = field(default_factory=list)


class HearthIntegrityHook(AgentHook):
    """Record tools, buffer ``on_stream``, run ``finalize_turn_reply`` before return."""

    def __init__(
        self,
        registry: ToolRegistry,
        state: TurnIntegrityState,
        *,
        channel_deliveries: list[str] | None = None,
        system_prompt: str | None = None,
        goal_save_tool: GoalSaveTool | None = None,
        detect_browser_turn: bool = False,
    ) -> None:
        super().__init__()
        self._registry = registry
        self._state = state
        self._channel_deliveries = channel_deliveries
        self._system_prompt = system_prompt
        self._goal_save_tool = goal_save_tool
        self._detect_browser_turn = detect_browser_turn

    def _guard(self, content: str | None, *, truncated: bool = False) -> str:
        """The reply that replaces ``content`` when it asks for a secret, else ''."""
        scope = browser_host_scope()
        names = [*self._registry.tool_names, *(rec.name for rec in self._state.tool_results)]
        browser_turn = (
            not self._detect_browser_turn
            or any(name.startswith("browser_") for name in names)
            or bool(scope is not None and (scope.last_page or scope.handoff))
        )
        handoff = _secret_request_handoff(content, truncated=truncated, browser_turn=browser_turn)
        if handoff == SECRET_REQUEST_HANDOFF and browser_turn and wants_payment(self._state.user_text):
            return CANNOT_PAY_REPLY
        return handoff

    def wants_streaming(self) -> bool:
        # Keep the provider on the non-streaming path; nothing reaches a channel
        # until ``finalize_content`` returns (same guarantee as buffered on_stream).
        return False

    async def before_iteration(self, context: AgentHookContext) -> None:
        del context
        update_turn(tools_offered=offered_tool_names(self._registry))

    async def before_execute_tools(self, context: AgentHookContext) -> None:
        response = context.response
        if response is not None and (handoff := self._guard(response.content)):
            response.content = handoff
            # Nanobot appends the assistant message before this callback, then
            # uses it for the next model request and the iteration trace.
            context.messages[-1]["content"] = handoff

    async def after_execute_tool(
        self,
        context: AgentHookContext,
        tool_call: Any,
        tool: Any,
        params: Any,
        result: Any,
    ) -> None:
        del context, tool
        name = str(getattr(tool_call, "name", "") or "unknown")
        text = "" if result is None else str(result)
        research_url = _research_url_for_tool(name, params)
        record = classify_tool_result(
            name,
            result if isinstance(result, str) else text,
            outcome="success",
            source="nanobot",
            research_url=research_url,
        )
        self._state.tool_results.append(record)
        from hearth_nb.tools.shortcuts import absorb_shortcut_names_from_untrusted_tool

        absorb_shortcut_names_from_untrusted_tool(name, text)
        if record.status == "ok":
            from hearth_nb.action_journal import record_non_undoable, undo_enabled
            from hearth_nb.reminders.runtime import get_reminder_turn_context

            if undo_enabled() and name == "send_outbound_message":
                ctx = get_reminder_turn_context()
                record_non_undoable(
                    chat_id=str(ctx.chat_id) if ctx else "hearth-nb",
                    action_type="send_outbound_message",
                    forward={"summary": text[:240]},
                    source_message_id=ctx.source_message_id if ctx else None,
                )

    async def on_execute_tool_error(
        self,
        context: AgentHookContext,
        tool_call: Any,
        tool: Any,
        params: Any,
        error: Any,
    ) -> None:
        del context, tool
        name = str(getattr(tool_call, "name", "") or "unknown")
        research_url = _research_url_for_tool(name, params)
        self._state.tool_results.append(
            classify_tool_result(
                name,
                str(error),
                outcome="failed",
                source="nanobot",
                research_url=research_url,
            )
        )

    def finalize_content(
        self, context: AgentHookContext | None, content: str | None, *, browser_scope: BrowserHostScope | None = None
    ) -> str | None:
        self._state.finalize_calls += 1
        response = getattr(context, "response", None)
        truncated = response is not None and getattr(response, "finish_reason", None) == "length"
        handoff = self._guard(content, truncated=truncated)
        if not handoff and response is not None and getattr(response, "should_execute_tools", False):
            return content
        scope = browser_scope or browser_host_scope()
        unmade = scope.unmade_edits_note(content) if scope is not None and not handoff else None
        incomplete = scope.incomplete_reply() if scope is not None and not handoff and unmade is None else ""
        form_reply = bool(incomplete and scope and (scope.form_values or scope.form_problems))
        if form_reply:
            handoff = self._guard(incomplete)
        if handoff:
            finalized = handoff
        elif incomplete and not form_reply:
            finalized = incomplete
        elif self._goal_save_tool is not None and not incomplete:
            finalized = self.goal_save_reply()
        else:
            content = incomplete or content
            if not content:
                if not any(rec.status == "approval_required" for rec in self._state.tool_results):
                    return content
                content = ""
            finalized = finalize_turn_reply(
                self._state.user_text,
                content,
                tool_results=self._state.tool_results,
                page_observations=self._state.page_observations,
                memory=self._state.memory,
                pattern_saved=self._state.pattern_saved,
                system_prompt=self._system_prompt,
            )
            finalized = audit_model_reply(
                self._state.user_text, finalized, tool_results=self._state.tool_results
            )
            if scope is not None:
                finalized = scope.mask_reply(finalized)
                if unmade:
                    finalized = f"{finalized}\n\n{unmade}"
            handoff = self._guard(finalized)
            if handoff:
                finalized = handoff
        if handoff and response is not None:
            response.content = handoff
            if truncated:
                response.finish_reason = "stop"
        self._state.finalized = True
        if self._channel_deliveries is not None:
            self._channel_deliveries.append(finalized)
        return finalized


    def goal_save_reply(self) -> str:
        assert self._goal_save_tool is not None
        return redact_reply(sanitize_assistant_reply(str(self._goal_save_tool.result)))
