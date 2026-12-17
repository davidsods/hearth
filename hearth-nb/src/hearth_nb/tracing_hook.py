"""Nanobot hook: write model, tool, and reply spans into local traces.db (HEA-139)."""

from __future__ import annotations

import time
import uuid
from typing import Any

from nanobot.agent.hook import AgentHook, AgentHookContext, AgentRunHookContext
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.providers.base import ToolCallRequest

from hearth_nb import tracing
from hearth_nb.flags import nb_browser_actions_enabled
from hearth_nb.mail import MAIL_READ_TOOL_NAMES
from hearth_nb.send.privacy import (
    mark_send_trace_user_message_redacted,
    redact_send_tool_trace_text,
    redact_send_trace_final_reply,
    redact_send_trace_user_message,
    send_privacy_redaction_needed,
)
from hearth_nb.tools.everyday import EVERYDAY_TOOL_NAME, EVERYDAY_TRACE_MARKER
from hearth_nb.tools.registry import offered_tool_names


def _trace_tool_name(tool_name: str) -> str:
    if tool_name == EVERYDAY_TOOL_NAME:
        return EVERYDAY_TRACE_MARKER
    return tool_name


def _redact_tool_trace_text(tool_name: str, text: str) -> str:
    if tool_name == "browser_fill":
        return "[redacted browser fill]"
    return redact_send_tool_trace_text(tool_name, text)


class TracingHook(AgentHook):
    """Record nanobot iterations into the same SQLite span rows as the old daemon."""

    def __init__(
        self,
        turn: tracing.TurnTrace,
        *,
        model_name: str,
        num_ctx: int,
        registry: ToolRegistry,
        tool_profile: str = "",
        intent: str = "",
    ) -> None:
        super().__init__()
        self._turn = turn
        self._model_name = model_name
        self._num_ctx = num_ctx
        self._registry = registry
        self.browser_fill_private = nb_browser_actions_enabled() and "browser_fill" in getattr(registry, "tool_names", ())
        if turn is not None: turn.browser_fill_private = self.browser_fill_private
        self._tool_profile = tool_profile
        self._intent = intent
        self.tools_invoked: list[str] = []
        self._send_approval_in_turn = False
        self._misrouted_outbound_send_redact = False
        self._iter_started: float | None = None

    @property
    def misrouted_outbound_send_redact(self) -> bool:
        return self._misrouted_outbound_send_redact

    def note_misrouted_outbound_send_redaction(self) -> None:
        self._misrouted_outbound_send_redact = True
        mark_send_trace_user_message_redacted(self._turn)

    def has_run_hooks(self) -> bool:
        return True

    def wants_streaming(self) -> bool:
        # Non-streaming responses preserve tool_calls on the fake-Ollama / OpenAI path.
        return False

    @property
    def send_approval_in_turn(self) -> bool:
        return self._send_approval_in_turn

    def note_send_approval_in_turn(self) -> None:
        self._send_approval_in_turn = True
        mark_send_trace_user_message_redacted(self._turn)

    def mark_send_invoked(self) -> None:
        from hearth_nb.send.flags import nb_send_enabled

        if not nb_send_enabled():
            return
        if "send_outbound_message" not in self.tools_invoked:
            self.tools_invoked.append("send_outbound_message")
        self._send_approval_in_turn = True
        mark_send_trace_user_message_redacted(self._turn)

    def _send_trace_redaction(self) -> bool:
        if self._misrouted_outbound_send_redact:
            return True
        return send_privacy_redaction_needed(
            tools_invoked=self.tools_invoked,
            send_approval_in_turn=self._send_approval_in_turn,
        )

    def _store(self) -> tracing.TraceStore | None:
        rt = self._turn.runtime
        return rt.store if rt is not None else None

    def _insert_span(
        self,
        *,
        name: str,
        kind: str,
        started_at: float,
        duration_ms: float,
        status: str = "ok",
        error: str | None = None,
        attrs: dict[str, Any],
    ) -> None:
        store = self._store()
        if store is None or not self._turn.enabled:
            return
        if kind == "tool" and (self.browser_fill_private or attrs.get("tool") in MAIL_READ_TOOL_NAMES):
            # Arguments, results, and exceptions can all contain mailbox content.
            attrs = {"tool": attrs["tool"]}
            error = None
        elif kind == "model" and (self.browser_fill_private or not MAIL_READ_TOOL_NAMES.isdisjoint(self.tools_invoked)):
            # Model responses and errors can quote earlier mail tool results.
            attrs = {
                key: value for key, value in attrs.items()
                if key not in {"input_messages", "output_messages", "tool_calls"}
            }
            error = None
        try:
            store.insert_span(
                {
                    "trace_id": self._turn.trace_id,
                    "span_id": uuid.uuid4().hex[:16],
                    "parent_span_id": None,
                    "name": name,
                    "kind": kind,
                    "started_at": started_at,
                    "duration_ms": round(duration_ms, 1),
                    "status": status,
                    "error": error,
                    "attrs": attrs,
                }
            )
        except Exception:
            tracing.logger.debug("trace span insert failed", exc_info=True)

    async def before_run(self, context: AgentRunHookContext) -> None:
        del context
        tracing.update_turn(
            model=self._model_name,
            num_ctx=self._num_ctx,
            tool_profile=self._tool_profile,
            intent=self._intent,
            tools_offered=offered_tool_names(self._registry),
        )

    async def before_iteration(self, context: AgentHookContext) -> None:
        del context
        self._iter_started = time.perf_counter()

    async def after_iteration(self, context: AgentHookContext) -> None:
        if not self._turn.enabled or context.response is None:
            return
        for call in context.tool_calls or []:
            name = str(getattr(call, "name", "") or "")
            if name == "send_outbound_message":
                self.mark_send_invoked()
                break
        usage = context.usage
        started = time.time()
        if self._iter_started is not None:
            duration_ms = max(0.0, (time.perf_counter() - self._iter_started) * 1000.0)
        else:
            duration_ms = float(usage.generation_ms) if usage is not None else 0.0
        self._iter_started = None
        red = self._turn.runtime.redactor if self._turn.runtime else tracing.Redactor()
        attrs: dict[str, Any] = {
            "model": self._model_name,
            "tools_offered": offered_tool_names(self._registry),
        }
        if usage is not None:
            attrs["input_tokens"] = usage.input_tokens
            attrs["output_tokens"] = usage.output_tokens
        send_redact = self._send_trace_redaction()
        if not send_redact:
            # Only the provider's assembled calls reach the trace.
            fills = [
                {
                    "id": call.id,
                    "name": call.name,
                    "arguments": tracing.redact_tool_call_args(call.name, call.arguments),
                }
                for call in context.response.tool_calls or []
                if call.name == "browser_fill"
            ]
            if fills:
                attrs["tool_calls"] = red.text(fills, tracing.MAX_MESSAGE_CHARS)
        out_source: str | None = None
        if context.response.content:
            out_source = context.response.content
        elif context.final_content:
            out_source = context.final_content
        if out_source:
            out_text = out_source
            if send_redact:
                out_text = redact_send_trace_final_reply(out_text, is_send_turn=True)
            clean = tracing.redact_message_tool_calls(out_text)
            attrs["output_messages"] = red.text(clean, tracing.MAX_MESSAGE_CHARS)
        if send_redact and getattr(context, "messages", None):
            clean = tracing.redact_message_tool_calls(context.messages)
            raw_in = red.text(clean, tracing.MAX_MESSAGE_CHARS)
            attrs["input_messages"] = redact_send_trace_user_message(raw_in, is_send_turn=True)
        status = "ok"
        error: str | None = None
        if context.error:
            status = "error"
            error = red.text(context.error, 1000)
        self._insert_span(
            name=f"chat {self._model_name}",
            kind="model",
            started_at=started - (duration_ms / 1000.0),
            duration_ms=duration_ms,
            status=status,
            error=error,
            attrs=attrs,
        )

    def record_code_invoked_tool(
        self,
        name: str,
        *,
        arguments: str | dict[str, Any],
        result: str,
        duration_ms: float = 0.0,
    ) -> None:
        """Record a tool Hearth ran in code before the nanobot loop (URL prefetch, etc.)."""
        traced = _trace_tool_name(name)
        if traced not in self.tools_invoked:
            self.tools_invoked.append(traced)
        red = self._turn.runtime.redactor if self._turn.runtime else tracing.Redactor()
        args = tracing.redact_tool_call_args(name, arguments)
        started = time.time()
        self._insert_span(
            name="running tool",
            kind="tool",
            started_at=started - (duration_ms / 1000.0),
            duration_ms=duration_ms,
            attrs={
                "tool": traced,
                "arguments": redact_send_tool_trace_text(
                    traced, red.text(args, tracing.MAX_MESSAGE_CHARS)
                ),
                "result": _redact_tool_trace_text(
                    traced, red.text(result, tracing.MAX_MESSAGE_CHARS)
                ),
                "source": "code",
            },
        )

    async def after_execute_tool(
        self,
        context: AgentHookContext,
        tool_call: ToolCallRequest,
        tool: Any,
        params: Any,
        result: Any,
    ) -> None:
        del context, tool
        name = str(getattr(tool_call, "name", "") or "unknown")
        traced = _trace_tool_name(name)
        if traced not in self.tools_invoked:
            self.tools_invoked.append(traced)
        if traced == "send_outbound_message":
            self.mark_send_invoked()
        red = self._turn.runtime.redactor if self._turn.runtime else tracing.Redactor()
        args = tracing.redact_tool_call_args(name, params)
        arg_text = redact_send_tool_trace_text(name, red.text(args, tracing.MAX_MESSAGE_CHARS))
        result_text = _redact_tool_trace_text(name, red.text(result, tracing.MAX_MESSAGE_CHARS))
        started = time.time()
        self._insert_span(
            name="running tool",
            kind="tool",
            started_at=started,
            duration_ms=0.0,
            attrs={
                "tool": traced,
                "arguments": arg_text,
                "result": result_text,
            },
        )

    async def on_execute_tool_error(
        self,
        context: AgentHookContext,
        tool_call: ToolCallRequest,
        tool: Any,
        params: Any,
        error: Any,
    ) -> None:
        del context, tool
        name = str(getattr(tool_call, "name", "") or "unknown")
        traced = _trace_tool_name(name)
        if traced not in self.tools_invoked:
            self.tools_invoked.append(traced)
        if traced == "send_outbound_message":
            self.mark_send_invoked()
        red = self._turn.runtime.redactor if self._turn.runtime else tracing.Redactor()
        args = tracing.redact_tool_call_args(name, params)
        started = time.time()
        self._insert_span(
            name="running tool",
            kind="tool",
            started_at=started,
            duration_ms=0.0,
            status="error",
            error=_redact_tool_trace_text(name, red.text(error, 1000))
            if name == "browser_fill" else red.text(error, 1000),
            attrs={
                "tool": traced,
                "arguments": redact_send_tool_trace_text(
                    name, red.text(args, tracing.MAX_MESSAGE_CHARS)
                ),
            },
        )

    async def after_run(self, context: AgentRunHookContext) -> None:
        self._turn.tools_invoked = list(self.tools_invoked)
        if context.final_content is not None:
            reply = context.final_content
            if self._send_trace_redaction():
                reply = redact_send_trace_final_reply(reply, is_send_turn=True)
            self._turn.final_reply = reply
        if context.error and not self._turn.error:
            self._turn.status = "error"
            red = self._turn.runtime.redactor if self._turn.runtime else tracing.Redactor()
            self._turn.error = red.text(context.error, 1000)

    def finalize_content(self, context: AgentHookContext, content: str | None) -> str | None:
        del context
        return content

    def record_deterministic_tool(
        self,
        name: str,
        *,
        result: str = "",
        status: str = "",
        channel: str = "",
        recipient_hash: str = "",
        text_len: int | None = None,
    ) -> None:
        """Record a tool that ran outside the nanobot agent loop (pattern preference save)."""
        traced = _trace_tool_name(name)
        if traced and traced not in self.tools_invoked:
            self.tools_invoked.append(traced)
        if traced == "send_outbound_message":
            self.mark_send_invoked()
        if self._turn is None:
            return
        red = self._turn.runtime.redactor if self._turn.runtime else tracing.Redactor()
        attrs: dict[str, Any] = {"tool": traced}
        if status:
            attrs["status"] = status
        if channel:
            attrs["channel"] = channel
        if recipient_hash:
            attrs["recipient_hash"] = recipient_hash
        if text_len is not None:
            attrs["text_len"] = int(text_len)
        if result:
            redacted = _redact_tool_trace_text(
                traced, red.text(result, tracing.MAX_MESSAGE_CHARS)
            )
            from hearth_nb.money_admin_privacy import redact_money_admin_tool_trace_text
            from hearth_nb.spending_totals_privacy import redact_spending_totals_tool_trace_text

            redacted = redact_spending_totals_tool_trace_text(traced, redacted)
            attrs["result"] = redact_money_admin_tool_trace_text(traced, redacted)
        self._insert_span(
            name="running tool",
            kind="tool",
            started_at=time.time(),
            duration_ms=0.0,
            attrs=attrs,
        )
