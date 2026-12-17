"""Browser fill values stay out of every local trace record."""

import asyncio
import json
import sqlite3
from contextlib import closing, nullcontext
from unittest.mock import AsyncMock

import httpx
import pytest
from nanobot.agent.runner import AgentRunner, AgentRunSpec
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.providers.base import LLMResponse, ToolCallRequest
from nanobot.providers.openai_compat_provider import OpenAICompatProvider
from nanobot.utils.llm_runtime import LLMRuntime
from openai import AsyncOpenAI

from hearth_nb import app, tracing
from hearth_nb.app import HearthOllamaProvider
from hearth_nb.browser.actions import ACTION_REFUSAL, BrowserFillTool
from hearth_nb.tracing_hook import TracingHook

_SENTINEL = "FILL-é中-🧪-98765"
_ESCAPED = f'"{_SENTINEL}"\\ñ'
_NUMBER = "73129"


def _unicode_escape(text, *, upper=False):
    raw = text.encode("utf-16-be")
    return "".join(
        r"\u" + (raw[i:i + 2].hex().upper() if upper else raw[i:i + 2].hex())
        for i in range(0, len(raw), 2)
    )


def _variants(value):
    return {value, json.dumps(value, ensure_ascii=True)[1:-1],
            _unicode_escape(value), _unicode_escape(value, upper=True)}


def _assert_clean_db(runtime, trace_id, *values):
    trace = runtime.store.full_trace(trace_id)
    assert trace is not None
    variants = set().union(*(_variants(value) for value in values))
    variants |= {
        json.dumps(value, ensure_ascii=False)[1:-1] for value in variants
    }
    with closing(sqlite3.connect(runtime.db_path)) as db:
        for table in ("turns", "spans", "events"):
            for row in db.execute(f"SELECT * FROM {table}"):
                for cell in row:
                    if isinstance(cell, str):
                        assert all(value not in cell for value in variants), (table, cell)
                    elif _NUMBER in values:
                        assert cell != int(_NUMBER)
    paths = [runtime.db_path, runtime.db_path.with_suffix(".db-wal")]
    for path in (path for path in paths if path.exists()):
        contents = path.read_bytes()
        for value in variants:
            assert value.encode() not in contents, (path.name, value)
    detail = tracing.format_trace_detail(trace)
    assert all(value not in detail for value in variants)
    return trace


@pytest.mark.parametrize("mode", [
    "success", "refusal", "tool-error", "model-error", "exception", "schema", "ignored", "no-tools",
])
@pytest.mark.parametrize("value", [_SENTINEL, _ESCAPED], ids=["plain", "escaped"])
def test_fill_value_absent_from_traced_nanobot_turn(tmp_path, monkeypatch, mode, value):
    asyncio.run(_run_traced_nanobot_turn(tmp_path, monkeypatch, mode, value))


async def _run_traced_nanobot_turn(tmp_path, monkeypatch, mode, value):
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
    finish = "refusal" if mode == "ignored" else "tool_calls"

    async def respond(*, messages, **kwargs):
        if mode == "no-tools" and kwargs["tools"] is not None:
            return LLMResponse(echo, [ToolCallRequest("unknown", "unknown_tool", {})])
        results = [m["content"] for m in messages if m["role"] == "tool"]
        if not results or mode == "no-tools":
            return LLMResponse(echo, [ToolCallRequest("fill", "browser_fill", args)], finish_reason=finish)
        if mode == "refusal":
            assert ACTION_REFUSAL in results[-1]
        if mode in {"success", "tool-error"}:
            tool.execute.assert_awaited_once_with(**args)
        tracing.trace_event("model-input", messages=messages, escaped=json.dumps(args))
        if mode == "exception":
            raise RuntimeError(echo)
        return LLMResponse(echo, finish_reason="error" if mode == "model-error" else "stop")

    provider = OpenAICompatProvider(api_key="test", default_model="test")
    provider.chat_stream_with_retry = respond

    try:
        expected = pytest.raises(RuntimeError, match="Model echo") if mode == "exception" else nullcontext()
        with expected:
            with runtime.turn(source="test", channel="cli", chat_id="fill", user_message=value) as turn:
                hook = TracingHook(turn, model_name="test", num_ctx=4096, registry=registry)
                padding = "x" * 1974
                tracing.trace_event(
                    f"early {value!r}", nested={"value": value}, clipped=padding + value + "x" * 30,
                )
                runtime.store.insert_span({
                    "trace_id": turn.trace_id, "name": "chat earlier", "kind": "model", "duration_ms": 0,
                    "attrs": {"input_messages": json.dumps(args)},
                })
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
        trace = _assert_clean_db(runtime, turn.trace_id, _SENTINEL, value)
        model_spans = [span for span in trace["spans"] if span["name"] == "chat test"]
        assert len(model_spans) == (1 if mode in {"ignored", "exception", "no-tools"} else 2)
        assert any(span["name"] == "chat earlier" for span in trace["spans"])
        assert trace["events"]
        assert "FILL-é" not in trace["events"][0]["attrs"]["clipped"]
        if mode not in {"exception", "no-tools"}:
            assert trace["final_reply"] == "Model echo [REDACTED]"
        if mode not in {"ignored", "schema", "no-tools"}:
            [fill] = [span for span in trace["spans"] if span["attrs"].get("tool") == "browser_fill"]
            assert fill["status"] == ("ok" if mode == "success" else "error")
        assert trace["status"] == ("error" if mode in {"exception", "model-error"} else "ok")
    finally:
        await provider.aclose()
        runtime.store.close()


def test_immediate_scrub_preserves_other_rows_and_isolates_bad_event(tmp_path):
    runtime = tracing.TracingRuntime(tmp_path / "traces.db")
    try:
        with runtime.turn(source="test", channel="cli", chat_id="fill", user_message="12") as turn:
            runtime.store.upsert_turn({
                "trace_id": turn.trace_id, "started_at": turn.started_at,
                "user_message": f"previous value {_SENTINEL}",
            })
            tracing.trace_event("before", short="quoted 1234", literal="keep …[ here",
                                typed=int(_NUMBER), secret=_SENTINEL, brackets="[]")
            tracing.trace_event("broken", text="\ud800")
            tracing.trace_event("after", text="still here")
            with closing(sqlite3.connect(runtime.db_path)) as reader:
                assert reader.execute("SELECT COUNT(*) FROM events").fetchone() == (2,)
                # Put the pre-registration payload in the main database as well as the WAL.
                reader.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            hook = TracingHook(turn, model_name="test", num_ctx=0, registry=ToolRegistry())
            hook.record_code_invoked_tool(
                "browser_fill", arguments=json.dumps({"value": _SENTINEL}), result="attempted",
            )
            ToolCallRequest("short", "browser_fill", {"value": "12"})
            ToolCallRequest("brackets", "browser_fill", {"value": "[]"})
            ToolCallRequest("typed", "browser_fill", {"value": _NUMBER})
            trace = _assert_clean_db(runtime, turn.trace_id, _SENTINEL, _NUMBER)
            assert trace["user_message"] == "previous value [REDACTED]"
        runtime.store.insert_event(turn.trace_id, "late", {"text": f"quoted {_SENTINEL}"}, 10)
        runtime.store.insert_event("unknown", "ignored", {"text": _SENTINEL}, 10)
        trace = _assert_clean_db(runtime, turn.trace_id, _SENTINEL, _NUMBER)
        assert trace["user_message"] == "[REDACTED]"
        events = {event["name"]: event["attrs"] for event in trace["events"]}
        assert events == {
            "before": {"short": "quoted 1234", "literal": "keep …[ here",
                       "typed": "[REDACTED]", "secret": "[REDACTED]", "brackets": "[REDACTED]"},
            "after": {"text": "still here"},
            "late": {"text": "quoted [REDACTED]"},
        }
    finally:
        runtime.store.close()


def test_evicted_trace_cannot_receive_direct_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(tracing, "_RECENT_TRACE_LIMIT", 1)
    runtime = tracing.TracingRuntime(tmp_path / "traces.db")
    try:
        for chat_id in ("old", "new"):
            with runtime.turn(source="test", channel="cli", chat_id=chat_id, user_message=chat_id) as turn:
                if chat_id == "old":
                    old_id = turn.trace_id
                    ToolCallRequest("fill", "browser_fill", {"value": _SENTINEL})
        runtime.store.insert_event(old_id, "late", {"echo": _SENTINEL}, 1)
        runtime.store.upsert_turn({"trace_id": old_id, "started_at": 1, "final_reply": _SENTINEL})
        trace = _assert_clean_db(runtime, old_id, _SENTINEL)
        assert trace["events"] == []
        assert trace["final_reply"] == ""
    finally:
        runtime.store.close()


@pytest.mark.parametrize("otel", [False, True], ids=["store", "otel"])
def test_late_model_span_registers_escaped_tool_call(tmp_path, otel):
    if otel:
        pytest.importorskip("opentelemetry.sdk.trace")
    runtime = tracing.TracingRuntime(tmp_path / "traces.db")
    messages = json.dumps([{"parts": [
        {"type": "text", "content": _unicode_escape(_SENTINEL, upper=True)},
        {"type": "tool_call", "name": "browser_fill",
         "arguments": {"value": _SENTINEL, "target": "#keep"}},
    ]}]).replace("browser_fill", r"browser\u005ffill")
    try:
        with runtime.turn(source="test", channel="cli", chat_id="fill", user_message=_SENTINEL) as turn:
            if otel:
                span = runtime.tracer.start_span("chat delayed", attributes={
                    "gen_ai.output.messages": messages,
                })
        if otel:
            span.end()
        else:
            runtime.store.insert_span({
                "trace_id": turn.trace_id, "name": "chat delayed", "kind": "model", "duration_ms": 0,
                "attrs": {"output_messages": messages},
            })
        trace = _assert_clean_db(runtime, turn.trace_id, _SENTINEL)
        assert trace["user_message"] == "[REDACTED]"
        [span] = trace["spans"]
        output = json.loads(span["attrs"]["output_messages"])
        assert output[0]["parts"][1]["arguments"] == {"value": "[REDACTED]", "target": "#keep"}
    finally:
        runtime.store.close()


def test_nested_error_propagates_fill_to_parent_without_crossing_tasks(tmp_path):
    runtime = tracing.TracingRuntime(tmp_path / "traces.db")

    async def nested():
        observed = asyncio.Event()
        done = asyncio.Event()

        async def fail():
            with pytest.raises(ValueError, match="child"):
                with runtime.turn(source="test", channel="cli", chat_id="parent", user_message="parent"):
                    tracing.trace_event("prior parent event", echo=_SENTINEL)
                    with runtime.turn(source="test", channel="cli", chat_id="child", user_message="child"):
                        ToolCallRequest("fill", "browser_fill", {"value": _SENTINEL})
                        observed.set()
                        await done.wait()
                        raise ValueError(f"child {_SENTINEL}")

        async def unrelated():
            await observed.wait()
            with runtime.turn(source="test", channel="cli", chat_id="unrelated", user_message="other"):
                tracing.trace_event("unrelated data", echo=_SENTINEL)
            done.set()

        await asyncio.gather(fail(), unrelated())

    try:
        asyncio.run(nested())
        traces = {row["user_message"]: runtime.store.full_trace(row["trace_id"])
                  for row in runtime.store.recent_turns()}
        assert traces["child"]["error"] == traces["parent"]["error"] == "ValueError: child [REDACTED]"
        assert traces["parent"]["events"][0]["attrs"]["echo"] == "[REDACTED]"
        assert traces["other"]["events"][0]["attrs"]["echo"] == _SENTINEL
    finally:
        runtime.store.close()


@pytest.mark.parametrize("mode", ["history", "discarded", "meal"])
def test_app_chat_db_and_wal_never_retain_fill(tmp_path, monkeypatch, mode):
    for key, value in {
        "HEARTH_DATA_DIR": str(tmp_path / "data"),
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:1/v1",
        "HEARTH_OLLAMA_MODEL": "llama3.2",
        "HEARTH_OLLAMA_NUM_CTX": "32768",
        "HEARTH_INTENT_ROUTER": "deterministic",
        "HEARTH_NB_HISTORY_ENABLED": "1",
        "HEARTH_NB_MEAL_PLANNING_ENABLED": "1",
        "HEARTH_TRACING": "1",
    }.items():
        monkeypatch.setenv(key, value)
    value = _NUMBER if mode == "meal" else _ESCAPED
    escaped = _unicode_escape(value, upper=True)
    calls = []

    def model(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            fn = {"name": "browser_fill", "arguments": json.dumps({"target": "#field", "value": value})}
            answer = {
                "content": f"Quoted {escaped}",
                "tool_calls": [{"id": "fill", "index": 0, "type": "function", "function": fn}],
            }
            finish = "refusal" if mode == "discarded" else "tool_calls"
            tracing.trace_event("pre-parse", raw=value, lower=_unicode_escape(value),
                                upper=escaped, typed=int(value) if mode == "meal" else None,
                                clipped=value[:9] + "… [truncated]")
        elif len(calls) == 2:
            assert mode == "history"
            assert any(ACTION_REFUSAL in m["content"] for m in body["messages"] if m["role"] == "tool")
            answer = {"content": f"The browser refused. Quoted {escaped}."}
            finish = "stop"
        else:
            assert mode == "history"
            transcript = json.dumps(body["messages"])
            assert "[REDACTED]" in transcript
            assert all(v not in transcript for v in _variants(value))
            answer = {"content": "The earlier request was refused."}
            finish = "stop"
        response = {
            "id": "test", "created": 0, "model": "llama3.2",
            "choices": [{"index": 0, "finish_reason": finish,
                         "delta" if body.get("stream") else "message": {"role": "assistant", **answer}}],
        }
        if body.get("stream"):
            return httpx.Response(200, text=f"data: {json.dumps(response)}\n\ndata: [DONE]\n\n",
                                  headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=response)

    real_provider = app._provider

    def provider(config, settings):
        if mode == "discarded":
            client = OpenAICompatProvider(default_model="llama3.2", api_key="test",
                                          api_base=settings.ollama_base_url)
        else:
            client = real_provider(config, settings)
        client._client = AsyncOpenAI(api_key="test", base_url=settings.ollama_base_url,
                                     http_client=httpx.AsyncClient(transport=httpx.MockTransport(model)))
        return client

    monkeypatch.setattr(app, "_provider", provider)
    settings = app.load_settings()
    runtime = tracing.get_tracing(settings)
    try:
        registry = ToolRegistry()
        registry.register(BrowserFillTool())
        prompt = f"Plan two dinners: {value}" if mode == "meal" else (
            f"Try browser_fill with this value: {value}"
        )
        first_reply = asyncio.run(app.chat(prompt, settings=settings, registry=registry))
        if mode == "meal":
            assert "usable meal plan" in first_reply
            assert not calls[0].get("stream")
        if mode == "history":
            reply = asyncio.run(app.chat("What happened earlier?", settings=settings, registry=registry))
            assert reply == "The earlier request was refused."
        assert len(calls) == (3 if mode == "history" else 1)
        turns = runtime.store.recent_turns()
        for turn in turns:
            trace = _assert_clean_db(runtime, turn["trace_id"], value)
            if trace["events"] and any(event["name"] == "pre-parse" for event in trace["events"]):
                event = next(event for event in trace["events"] if event["name"] == "pre-parse")
                assert trace["user_message"].endswith("[REDACTED]")
                assert event["attrs"]["clipped"] == "[REDACTED]"
                assert trace["final_reply"]
    finally:
        runtime.store.close()
