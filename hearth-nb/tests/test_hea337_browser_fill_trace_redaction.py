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

@pytest.fixture(autouse=True)
def _read_only_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests cover the read-only browser; HEA-416 turned the rest on by default."""
    for name in ("ACTIONS", "QWEN_ENTRY", "SITE_LINKS"):
        monkeypatch.setenv(f"HEARTH_NB_BROWSER_{name}_ENABLED", "0")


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


def _fake_span(name, attributes, trace_id, events=()):
    return SimpleNamespace(
        name=name, attributes=attributes, events=list(events), parent=None, status=None,
        start_time=0, end_time=0, context=SimpleNamespace(trace_id=int(trace_id, 16), span_id=1),
    )


def _all_spans(runtime):
    with closing(sqlite3.connect(runtime.db_path)) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(r) for r in db.execute("SELECT * FROM spans")]
    for row in rows:
        row["attrs"] = json.loads(row["attrs"] or "{}")
    return rows


def _capture_exports(runtime, monkeypatch):
    """Record the spans the redacting processor forwards to the exporter."""
    seen = []
    if runtime.tracer is not None:
        exporter = runtime.span_processors()[0].span_exporter
        export = exporter.export

        def capture(spans):
            seen.extend(spans)
            return export(spans)

        monkeypatch.setattr(exporter, "export", capture)
    return seen


def _emit_span(runtime, name, attributes, trace_id, record=None):
    if runtime.tracer is not None:
        span = runtime.tracer.start_span(name, attributes=attributes)
        if record is not None:
            span.record_exception(record)
        span.end()
    else:
        events = [] if record is None else [SimpleNamespace(name="exception", attributes={
            "exception.type": type(record).__name__, "exception.message": str(record),
            "exception.stacktrace": f"Traceback ...\n{type(record).__name__}: {record}",
        })]
        span = _fake_span(name, attributes, trace_id, events)
        runtime.store.insert_span(tracing.summarize_span(span, runtime.redactor))


def test_malformed_nested_fill_arguments_are_replaced_as_a_blob():
    nested = {"target": "#field", "payload": {"value": _FILL}}
    for args in (nested, json.dumps(nested)):
        assert tracing.redact_tool_call_args("browser_fill", args) == "[REDACTED]"
    assert tracing.redact_tool_call_args("browser_fill", {"value": _FILL}) == "[REDACTED]"
    assert tracing.redact_tool_call_args("browser_fill", {**_ARGS, "extra": 1}) == "[REDACTED]"
    assert tracing.redact_tool_call_args("browser_fill", _ARGS) == _REDACTED_ARGS


def test_approval_run_never_exports_raw_fill_value(tmp_path, monkeypatch):
    runtime = tracing.TracingRuntime(tmp_path / "traces.db")
    entry = {
        "tool_name": "browser_fill", "args": dict(_ARGS), "tool_call_id": "a1",
        "part_kind": "tool-call",
    }
    other = {"tool_name": "browser_open", "args": {"url": "https://example.com"},
             "tool_call_id": "c1", "part_kind": "tool-call"}
    final_result = json.dumps({
        "calls": [other], "approvals": [entry], "metadata": {},
        "validated_args": {"a1": dict(_ARGS)},
    })
    attributes = {"gen_ai.operation.name": "invoke_agent", "final_result": final_result}
    with closing(runtime.store):
        exported = _capture_exports(runtime, monkeypatch)
        with runtime.turn(source="test", channel="cli", chat_id="fill", user_message="Fill.") as turn:
            pass
        _emit_span(runtime, "invoke_agent agent", attributes, turn.trace_id)
        if runtime.tracer is not None:
            assert _FILL not in repr([s.attributes for s in exported])
            clean = json.loads([s for s in exported if s.name == "invoke_agent agent"][0].attributes["final_result"])
        [row] = [r for r in _all_spans(runtime) if r["kind"] == "agent"]
        if runtime.tracer is None:
            clean = json.loads(row["attrs"]["final_result"])
        redacted = {**entry, "args": _REDACTED_ARGS}
        assert clean["approvals"] == [redacted]
        assert clean["calls"] == [other]
        assert clean["validated_args"] == {"a1": _REDACTED_ARGS}
        _assert_clean_db(runtime, _FILL)


def test_overlong_fill_validation_error_is_redacted_everywhere(tmp_path, monkeypatch):
    overlong = _FILL + "x" * 3000
    message = (
        "1 validation error for browser_fill\nvalue\n  String should have at most 2048 "
        f"characters [type=string_too_long, input_value='{overlong}', input_type=str]"
    )
    errors = [{"type": "string_too_long", "loc": ["value"],
               "msg": "String should have at most 2048 characters", "input": overlong}]
    tool_attrs = {
        "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "browser_fill",
        "gen_ai.tool.call.arguments": json.dumps({"target": "#field", "value": overlong}),
        "gen_ai.tool.call.result": json.dumps(errors),
    }
    retry_input = json.dumps([
        {"role": "assistant", "parts": [{"type": "tool_call", "id": "f1",
                                          "name": "browser_fill", "arguments": {
                                              "target": "#field", "value": overlong}}]},
        {"role": "user", "parts": [{"type": "tool_call_response", "id": "f1",
                                     "name": "browser_fill", "result": errors}]},
    ])
    model_attrs = {"gen_ai.operation.name": "chat", "gen_ai.input.messages": retry_input}
    runtime = tracing.TracingRuntime(tmp_path / "traces.db")
    with closing(runtime.store):
        with runtime.turn(source="test", channel="cli", chat_id="fill", user_message="Fill.") as turn:
            pass
        exported = _capture_exports(runtime, monkeypatch)
        _emit_span(runtime, "execute_tool browser_fill", tool_attrs, turn.trace_id,
                   ValueError(message))
        _emit_span(runtime, "chat test", model_attrs, turn.trace_id)
        for out in exported:
            assert overlong not in repr(out.attributes)
            for ev in out.events:
                assert overlong not in repr(dict(ev.attributes or {}))
                if ev.name == "exception":
                    assert ev.attributes["exception.type"] == "ValueError"
                    assert ev.attributes["exception.message"] == "[REDACTED]"
                    assert ev.attributes["exception.stacktrace"] == "[REDACTED]"
        rows = _all_spans(runtime)
        [model_row] = [r for r in rows if r["kind"] == "model"]
        retry = json.loads(model_row["attrs"]["input_messages"])[1]["parts"][0]
        assert retry["result"] == [{"type": "string_too_long"}]
        _assert_clean_db(runtime, _FILL, overlong)


def test_fill_exception_status_description_is_redacted(tmp_path, monkeypatch):
    runtime = tracing.TracingRuntime(tmp_path / "traces.db")
    name = "execute_tool browser_fill"
    attrs = {"gen_ai.tool.name": "browser_fill"}
    error = ValueError(f"Unable to fill field with {_FILL}")
    with closing(runtime.store):
        with runtime.turn(source="test", channel="cli", chat_id="fill", user_message="Fill.") as turn:
            pass
        exported = _capture_exports(runtime, monkeypatch)
        if runtime.tracer is not None:
            from opentelemetry.trace import Status, StatusCode

            with runtime.tracer.start_as_current_span(name, attributes=attrs) as span:
                span.record_exception(error)
                span.set_status(Status(StatusCode.ERROR, str(error)))
            [out] = exported
            assert out.status.status_code == StatusCode.ERROR
            assert out.status.description == "[REDACTED]"
            assert _FILL not in out.to_json()
        else:
            monkeypatch.setattr(tracing, "StatusCode", SimpleNamespace(ERROR="ERROR"), raising=False)

        # Exercise an unprocessed span whose only error text is its description.
        raw = _fake_span(name, attrs, turn.trace_id)
        raw.status = SimpleNamespace(status_code=tracing.StatusCode.ERROR, description=str(error))
        row = tracing.summarize_span(raw, runtime.redactor)
        assert row["status"] == "error"
        assert row["error"] == "[REDACTED]"
        runtime.store.insert_span(row)
        _assert_clean_db(runtime, _FILL)


def test_named_fill_span_without_tool_name_attr_redacts_status_description(tmp_path, monkeypatch):
    runtime = tracing.TracingRuntime(tmp_path / "traces.db")
    name = "execute_tool browser_fill"
    attrs = {"gen_ai.tool.call.arguments": json.dumps(_ARGS)}
    error = ValueError(f"Unable to fill field with {_FILL}")
    with closing(runtime.store):
        with runtime.turn(source="test", channel="cli", chat_id="fill", user_message="Fill.") as turn:
            pass
        exported = _capture_exports(runtime, monkeypatch)
        if runtime.tracer is not None:
            from opentelemetry.trace import Status, StatusCode

            with runtime.tracer.start_as_current_span(name, attributes=attrs) as span:
                span.record_exception(error)
                span.set_status(Status(StatusCode.ERROR, str(error)))
            [out] = exported
            assert "gen_ai.tool.name" not in (out.attributes or {})
            assert out.status.status_code == StatusCode.ERROR
            assert out.status.description == "[REDACTED]"
            assert _FILL not in out.to_json()
        else:
            monkeypatch.setattr(tracing, "StatusCode", SimpleNamespace(ERROR="ERROR"), raising=False)

        raw = _fake_span(name, attrs, turn.trace_id)
        raw.status = SimpleNamespace(status_code=tracing.StatusCode.ERROR, description=str(error))
        row = tracing.summarize_span(raw, runtime.redactor)
        assert row["status"] == "error"
        assert row["error"] == "[REDACTED]"
        assert _FILL not in json.dumps(row)
        runtime.store.insert_span(row)
        _assert_clean_db(runtime, _FILL)
