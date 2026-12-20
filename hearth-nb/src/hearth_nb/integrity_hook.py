"""Nanobot hooks: record tool results, buffer streams, verify in ``finalize_content``."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from nanobot.agent.hook import AgentHook, AgentHookContext
from nanobot.agent.tools.registry import ToolRegistry

from hearth_nb.action_verify import ToolResultRecord, classify_tool_result
from hearth_nb.browser.runtime import browser_host_scope
from hearth_nb.reply_sanitize import sanitize_assistant_reply
from hearth_nb.research_url_policy import normalize_research_url
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.turn_trace import update_turn
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.tools.registry import offered_tool_names


if TYPE_CHECKING:
    from hearth_nb.browser.evidence import PageObservation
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
    ) -> None:
        super().__init__()
        self._registry = registry
        self._state = state
        self._channel_deliveries = channel_deliveries
        self._system_prompt = system_prompt
        self._goal_save_tool = goal_save_tool

    def wants_streaming(self) -> bool:
        # Keep the provider on the non-streaming path; nothing reaches a channel
        # until ``finalize_content`` returns (same guarantee as buffered on_stream).
        return False

    async def before_iteration(self, context: AgentHookContext) -> None:
        del context
        update_turn(tools_offered=offered_tool_names(self._registry))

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
            text,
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

    def finalize_content(self, context: AgentHookContext, content: str | None) -> str | None:
        self._state.finalize_calls += 1
        response = getattr(context, "response", None)
        if response is not None and getattr(response, "should_execute_tools", False):
            return content
        scope = browser_host_scope()
        if scope is not None and scope.shown_listing_results is not None:
            for index, record in enumerate(self._state.tool_results):
                if record.source == "nanobot" and record.name in {"browser_read", "browser_find_links"}:
                    unconfirmed = (record.name, record.content) not in scope.shown_listing_results
                    self._state.tool_results[index] = replace(record, link_listing_unconfirmed=unconfirmed)
        if self._goal_save_tool is not None:
            finalized = self.goal_save_reply()
        else:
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
        self._state.finalized = True
        if self._channel_deliveries is not None:
            self._channel_deliveries.append(finalized)
        return finalized


    def goal_save_reply(self) -> str:
        assert self._goal_save_tool is not None
        return redact_secrets(sanitize_assistant_reply(str(self._goal_save_tool.result)))
