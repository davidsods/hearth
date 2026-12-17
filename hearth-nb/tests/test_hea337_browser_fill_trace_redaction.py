"""Browser fill arguments are redacted before traces or history are written."""

import asyncio
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.providers.base import LLMResponse, ToolCallRequest
from openai import AsyncOpenAI

from hearth_nb import app, tracing
from hearth_nb.browser.actions import BrowserFillTool
from hearth_nb.thread_history import ThreadHistory
from hearth_nb.tracing_hook import TracingHook

_FILL_START = "PrivateFillStart"
_FILL_END = "PrivateFillEnd"
_FILL = _FILL_START + _FILL_END
_ARGS = {"target": "#field", "value": _FILL}
_REDACTED_ARGS = {"target": "#field", "value": "[REDACTED]"}


def _assert_clean_db(runtime, *sentinels):
    with closing(sqlite3.connect(runtime.db_path)) as db:
        for table in ("turns", "spans", "events"):
            for row in db.execute(f"SELECT * FROM {table}"):
                for cell in row:
                    if isinstance(cell, str):
                        assert all(value not in cell for value in sentinels), (table, cell)
    for path in (runtime.db_path, runtime.db_path.with_suffix(".db-wal")):
        contents = path.read_bytes()
        assert all(value.encode() not in contents for value in sentinels), path.name


@pytest.mark.parametrize("split_args", [False, True], ids=["complete", "partial-deltas"])
def test_app_chat_db_and_wal_never_retain_fill(tmp_path, monkeypatch, split_args):
    for key, value in {
        "HEARTH_DATA_DIR": str(tmp_path / "data"),
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:1/v1",
        "HEARTH_OLLAMA_MODEL": "llama3.2",
        "HEARTH_INTENT_ROUTER": "deterministic",
        "HEARTH_NB_HISTORY_ENABLED": "1",
        "HEARTH_TRACING": "1",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(TracingHook, "wants_streaming", lambda self: True)

    def call(fragment, *, first=True):
        fn = {"arguments": fragment}
        item = {"index": 0, "function": fn}
        if first:
            fn["name"] = "browser_fill"
            item.update(id="fill", type="function")
        return item

    def packet(message, finish):
        return {
            "id": "test", "created": 0, "model": "llama3.2",
            "choices": [{"index": 0, "finish_reason": finish, "delta": message}],
        }

    requests = []

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        assert body["stream"] is True
        if len(requests) == 1:
            args = json.dumps(_ARGS)
            if split_args:
                split = args.index(_FILL_END)
                packets = [
                    packet({"role": "assistant", "tool_calls": [call(args[:split])]}, None),
                    packet({"tool_calls": [call(args[split:], first=False)]}, "tool_calls"),
                ]
            else:
                packets = [packet({"role": "assistant", "tool_calls": [call(args)]}, "tool_calls")]
        else:
            packets = [packet({"role": "assistant", "content": "The browser refused."}, "stop")]
        events = "".join(f"data: {json.dumps(p)}\n\n" for p in packets)
        return httpx.Response(
            200, text=events + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"},
        )

    def client(**kwargs):
        kwargs["http_client"] = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        return AsyncOpenAI(**kwargs)

    monkeypatch.setattr("nanobot.providers.openai_compat_provider.AsyncOpenAI", client)
    settings = app.load_settings()
    runtime = tracing.get_tracing(settings)
    assert runtime is not None
    with closing(runtime.store):
        registry = ToolRegistry()
        registry.register(BrowserFillTool())
        reply = asyncio.run(
            app.chat("Try browser_fill on the form.", settings=settings, registry=registry)
        )
        assert reply == "The browser refused."
        assert len(requests) == 2
        [turn] = runtime.store.recent_turns()
        spans = runtime.store.spans_for(turn["trace_id"])
        [calls] = [s["attrs"]["tool_calls"] for s in spans if "tool_calls" in s["attrs"]]
        assert json.loads(calls) == [{"id": "fill", "name": "browser_fill", "arguments": _REDACTED_ARGS}]
        [tool_args] = [s["attrs"]["arguments"] for s in spans if s["attrs"].get("tool") == "browser_fill"]
        assert json.loads(tool_args) == _REDACTED_ARGS
        _assert_clean_db(runtime, _FILL, _FILL_START, _FILL_END)


@pytest.mark.parametrize("args", [f'{{"value": "{_FILL}"', json.dumps([_FILL]), [_FILL]])
def test_malformed_fill_arguments_are_replaced_as_a_blob(tmp_path, args):
    runtime = tracing.TracingRuntime(tmp_path / "traces.db")
    with closing(runtime.store):
        with runtime.turn(source="test", channel="cli", chat_id="fill", user_message="Fill.") as turn:
            hook = TracingHook(turn, model_name="test", num_ctx=0, registry=ToolRegistry())
            response = LLMResponse(None, [ToolCallRequest("fill", "browser_fill", args)])
            context = SimpleNamespace(response=response, tool_calls=response.tool_calls, usage=None,
                                      final_content=None, error=None)
            asyncio.run(hook.after_iteration(context))
            hook.record_code_invoked_tool("browser_fill", arguments=args, result="Refused.")
        model, tool = runtime.store.spans_for(turn.trace_id)
        assert json.loads(model["attrs"]["tool_calls"])[0]["arguments"] == "[REDACTED]"
        assert tool["attrs"]["arguments"] == "[REDACTED]"
        _assert_clean_db(runtime, _FILL)


def test_delayed_span_redacts_fill_without_turn_context(tmp_path, monkeypatch):
    runtime = tracing.TracingRuntime(tmp_path / "traces.db")
    parts = [
        {"type": "tool_call", "name": "browser_fill", "arguments": _ARGS},
        {"type": "tool_call", "name": "browser_open", "arguments": {"url": "https://example.com"}},
    ]
    messages = json.dumps([{"parts": parts}])
    attributes = {"gen_ai.input.messages": messages, "gen_ai.output.messages": messages}
    with closing(runtime.store):
        if runtime.tracer is not None:
            exporter = runtime.span_processors()[0].span_exporter
            export = exporter.export

            def check_export(spans):
                assert tracing.current_turn() is None
                assert _FILL not in repr([s.attributes for s in spans])
                return export(spans)

            monkeypatch.setattr(exporter, "export", check_export)

        with runtime.turn(source="test", channel="cli", chat_id="fill", user_message="Fill.") as turn:
            if runtime.tracer is not None:
                span = runtime.tracer.start_span("chat delayed", attributes=attributes)
            else:
                span = SimpleNamespace(
                    name="chat delayed", attributes=attributes, parent=None, status=None,
                    start_time=0, end_time=0,
                    context=SimpleNamespace(trace_id=int(turn.trace_id, 16), span_id=1),
                )
        assert tracing.current_turn() is None
        if runtime.tracer is not None:
            span.end()
        else:
            runtime.store.insert_span(tracing.summarize_span(span, runtime.redactor))
        [row] = runtime.store.spans_for(turn.trace_id)
        expected = [{"parts": [{**parts[0], "arguments": _REDACTED_ARGS}, parts[1]]}]
        assert json.loads(row["attrs"]["input_messages"]) == expected
        assert json.loads(row["attrs"]["output_messages"]) == expected
        _assert_clean_db(runtime, _FILL)


def test_structured_fill_arguments_are_redacted_in_turn_row_and_history(tmp_path):
    payload = json.dumps({"tool_calls": [{
        "function": {"name": "browser_fill", "arguments": json.dumps(_ARGS)},
    }]})
    expected = {"tool_calls": [{
        "function": {"name": "browser_fill", "arguments": json.dumps(_REDACTED_ARGS)},
    }]}
    runtime = tracing.TracingRuntime(tmp_path / "traces.db")
    with closing(runtime.store):
        with runtime.turn(source="test", channel="cli", chat_id="fill", user_message="Fill.") as turn:
            turn.final_reply = payload
        assert json.loads(runtime.store.find_turn(turn.trace_id)["final_reply"]) == expected
        _assert_clean_db(runtime, _FILL)

    workspace = tmp_path / "nb"
    workspace.mkdir()
    history = ThreadHistory(workspace, "fill", 4096)
    history.append("Fill.", payload)
    assert json.loads(history.messages(4096)[-1]["content"]) == expected
