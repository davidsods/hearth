"""Browser fill values stay out of every local trace record."""

import json
import sqlite3
from contextlib import closing, nullcontext
from unittest.mock import AsyncMock

import pytest
from nanobot.agent.runner import AgentRunner, AgentRunSpec
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.providers.base import LLMResponse, ToolCallRequest
from nanobot.providers.openai_compat_provider import OpenAICompatProvider
from nanobot.utils.llm_runtime import LLMRuntime

from hearth_nb import tracing
from hearth_nb.app import HearthOllamaProvider
from hearth_nb.browser.actions import ACTION_REFUSAL, BrowserFillTool
from hearth_nb.tracing_hook import TracingHook

_SENTINEL = "FILL_SENTINEL_XYZ_98765"


def _assert_clean_db(runtime, trace_id):
    trace = runtime.store.full_trace(trace_id)
    assert trace is not None
    assert _SENTINEL not in json.dumps(trace)
    assert _SENTINEL not in repr(runtime.store.spans_for(trace_id))
    assert _SENTINEL not in tracing.format_trace_detail(trace)
    with closing(sqlite3.connect(runtime.db_path)) as db:
        for (table,) in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'"):
            assert _SENTINEL not in repr(db.execute(f'SELECT * FROM "{table}"').fetchall()), table
    for path in runtime.db_path.parent.glob("traces.db*"):
        assert _SENTINEL.encode() not in path.read_bytes(), path.name
    return trace


@pytest.mark.parametrize("mode", [
    "success", "refusal", "tool-error", "model-error", "exception", "schema", "ignored", "no-tools",
])
@pytest.mark.parametrize("value", [_SENTINEL, f'"{_SENTINEL}"\\ñ'], ids=["plain", "escaped"])
@pytest.mark.asyncio
async def test_fill_value_absent_from_traced_nanobot_turn(tmp_path, monkeypatch, mode, value):
    runtime = tracing.TracingRuntime(tmp_path / "traces.db")
    registry = ToolRegistry()
    tool = BrowserFillTool()
    registry.register(tool)
    if mode == "success":
        monkeypatch.setattr(tool, "execute", AsyncMock(return_value=f"Filled {value!r}"))
    elif mode == "tool-error":
        monkeypatch.setattr(tool, "execute", AsyncMock(side_effect=ValueError(value)))

    echo = f"Model echo {value}"
    args = {"target": "invalid target" if mode == "schema" else "#field", "value": value}
    call = ToolCallRequest("fill", "browser_fill", args)
    finish = "refusal" if mode == "ignored" else "tool_calls"

    async def respond(*, messages, **kwargs):
        if mode == "no-tools" and kwargs["tools"] is not None:
            return LLMResponse(echo, [ToolCallRequest("unknown", "unknown_tool", {})])
        results = [m["content"] for m in messages if m["role"] == "tool"]
        if not results or mode == "no-tools":
            return LLMResponse(echo, [call], finish_reason=finish)
        if mode == "refusal":
            assert ACTION_REFUSAL in results[-1]
        if mode in {"success", "tool-error"}:
            tool.execute.assert_awaited_once_with(**args)
        tracing.trace_event("model-input", messages=messages, escaped=json.dumps(args))
        if mode == "exception":
            raise RuntimeError(echo)
        return LLMResponse(echo, finish_reason="error" if mode == "model-error" else "stop")

    if mode == "no-tools":
        monkeypatch.setattr(OpenAICompatProvider, "chat_stream_with_retry", AsyncMock(side_effect=respond))
        provider = HearthOllamaProvider(
            api_key="test", api_base="http://127.0.0.1:1/v1",
            model="test", keep_alive="0", num_ctx=4096,
        )
    else:
        provider = OpenAICompatProvider(api_key="test", default_model="test")
        provider.chat_stream_with_retry = respond

    try:
        expected = pytest.raises(RuntimeError, match="Model echo") if mode == "exception" else nullcontext()
        with expected:
            with runtime.turn(source="test", channel="cli", chat_id="fill", user_message=value) as turn:
                hook = TracingHook(turn, model_name="test", num_ctx=4096, registry=registry)
                padding = "x" * (1980 - value.index(_SENTINEL) - len(_SENTINEL))
                tracing.trace_event(
                    f"early {value!r}", nested={"value": value}, clipped=padding + value + "x" * 30,
                )
                with tracing.hearth_span("chat earlier", **{"gen_ai.input.messages": json.dumps(args)}):
                    pass
                spec = AgentRunSpec(
                    initial_messages=[{"role": "user", "content": value}], tools=registry,
                    runtime=LLMRuntime.capture(provider, "test", context_window_tokens=0),
                    max_iterations=1 if mode == "no-tools" else 3,
                    max_tool_result_chars=4000, hook=hook,
                    consolidate_history=AsyncMock(return_value=None),
                )
                result = await AgentRunner().run(spec)
                # The app can overwrite the hook's final reply during completion.
                turn.final_reply = result.final_content
                if mode == "no-tools":
                    assert result.stop_reason == "max_iterations"
                else:
                    assert result.final_content == echo
        trace = _assert_clean_db(runtime, turn.trace_id)
        model_spans = [span for span in trace["spans"] if span["name"] == "chat test"]
        assert len(model_spans) == (1 if mode in {"ignored", "exception", "no-tools"} else 2)
        assert any(span["name"] == "chat earlier" for span in trace["spans"])
        assert trace["events"]
        if mode not in {"ignored", "schema", "no-tools"}:
            [fill] = [span for span in trace["spans"] if span["attrs"].get("tool") == "browser_fill"]
            assert fill["status"] == ("ok" if mode == "success" else "error")
        assert trace["status"] == ("error" if mode in {"exception", "model-error"} else "ok")
    finally:
        await provider.aclose()
        runtime.store.close()


def test_code_invoked_fill_is_scoped_to_its_trace(tmp_path):
    runtime = tracing.TracingRuntime(tmp_path / "traces.db")
    try:
        with runtime.turn(source="test", channel="cli", chat_id="fill", user_message="123") as turn:
            hook = TracingHook(turn, model_name="test", num_ctx=0, registry=ToolRegistry())
            tracing.trace_event("before", short="quoted 1234", otel=_SENTINEL)
            with pytest.raises(ValueError, match=_SENTINEL), tracing.hearth_span(
                "execute_tool browser_fill",
                **{"gen_ai.tool.name": "browser_fill",
                   "gen_ai.tool.call.arguments": json.dumps({"value": _SENTINEL})},
            ):
                raise ValueError(_SENTINEL)
            hook.record_code_invoked_tool(
                "browser_fill", arguments=json.dumps({"value": "123"}), result="123",
            )
            with runtime.turn(source="test", channel="cli", chat_id="other", user_message="1234") as other:
                tracing.trace_event("unrelated", text="quoted 1234")
                with tracing.hearth_span("chat other", **{"gen_ai.output.messages": "Mention browser_fill"}):
                    pass
        fill_trace = _assert_clean_db(runtime, turn.trace_id)
        assert fill_trace["user_message"] == ""
        assert fill_trace["events"][0]["attrs"]["short"] == ""
        other_trace = runtime.store.full_trace(other.trace_id)
        assert other_trace["user_message"] == "1234"
        assert other_trace["events"][0]["attrs"]["text"] == "quoted 1234"
        assert other_trace["spans"][0]["attrs"]["output_messages"] == "Mention browser_fill"
    finally:
        runtime.store.close()
