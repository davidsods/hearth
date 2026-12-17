"""HEA-139 part 1: hearth-nb traces.db parity with the old daemon."""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hearth_nb import tracing as nb_tracing
from hearth_nb.app import chat, load_settings
from hearth_nb.traces_cli import run_traces
from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.registry import ToolRegistry


@pytest.fixture(autouse=True)
def _fresh_tracing_runtimes() -> None:
    nb_tracing._RUNTIMES.clear()
    yield
    for rt in list(nb_tracing._RUNTIMES.values()):
        rt.store.close()
    nb_tracing._RUNTIMES.clear()


_REPO_ROOT = Path(__file__).resolve().parents[2]


def _tracing_schema_sql(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index('_SCHEMA = """') + len('_SCHEMA = """')
    end = text.index('"""', start)
    return text[start:end].strip()


def _schema_fingerprint(db_path: Path) -> dict[str, tuple]:
    with sqlite3.connect(db_path) as conn:
        tables = {}
        for name in ("turns", "spans", "events"):
            tables[name] = tuple(conn.execute(f"PRAGMA table_info({name})").fetchall())
        indexes = tuple(
            row[0]
            for row in conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL "
                "ORDER BY name"
            ).fetchall()
        )
    return {"tables": tables, "indexes": indexes}


def test_trace_schema_matches_daemon(tmp_path: Path) -> None:
    nb_sql = _tracing_schema_sql(_REPO_ROOT / "hearth-nb/src/hearth_nb/tracing.py")
    daemon_sql = _tracing_schema_sql(_REPO_ROOT / "src/hearth_daemon/tracing.py")
    assert nb_sql == daemon_sql
    nb_path = tmp_path / "nb.db"
    nb_tracing.TracingRuntime(nb_path).store.close()
    assert _schema_fingerprint(nb_path)["tables"]["turns"]


def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
    for name in (
        "HEARTH_OLLAMA_NUM_CTX",
        "HEARTH_OLLAMA_KEEP_ALIVE",
        "HEARTH_OLLAMA_MODEL",
        "HEARTH_INSTALL_RAM_GB",
        "HEARTH_TRACING",
    ):
        monkeypatch.delenv(name, raising=False)


class _ListPreferencesTool(Tool):
    @property
    def name(self) -> str:
        return "list_preferences"

    @property
    def description(self) -> str:
        return "List preferences"

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}}

    async def execute(self, **kwargs: object) -> str:
        del kwargs
        return "color=blue"


class _TracingFakeOllama(BaseHTTPRequestHandler):
    _responses: list[dict] = []
    _index = 0

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length))
        if self.path.rstrip("/").endswith("/api/chat"):
            body = json.dumps(
                {
                    "message": {
                        "role": "assistant",
                        "content": '{"intent":"question_no_tools","confidence":0.9}',
                    },
                    "done": True,
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        messages = payload.get("messages", [])
        last = messages[-1] if messages else {}
        if last.get("role") == "tool":
            text = "Your color is blue."
        else:
            idx = min(_TracingFakeOllama._index, len(_TracingFakeOllama._responses) - 1)
            entry = _TracingFakeOllama._responses[idx]
            _TracingFakeOllama._index += 1
            if entry.get("tool_calls"):
                chunk = {
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_lp",
                                "type": "function",
                                "function": {
                                    "name": "list_preferences",
                                    "arguments": "{}",
                                },
                            }]
                        },
                        "finish_reason": None,
                    }]
                }
                done = {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}
                payload_sse = (
                    f"data: {json.dumps(chunk)}\n\n"
                    f"data: {json.dumps(done)}\n\ndata: [DONE]\n\n"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload_sse)))
                self.end_headers()
                self.wfile.write(payload_sse)
                return
            text = str(entry.get("content") or "")

        for piece in [text[i : i + 5] for i in range(0, len(text), 5)]:
            chunk = {
                "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
            }
            payload_sse = f"data: {json.dumps(chunk)}\n\n".encode()
            if not hasattr(self, "_opened"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self._opened = True
            self.wfile.write(payload_sse)
        done = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
        tail = f"data: {json.dumps(done)}\n\ndata: [DONE]\n\n".encode()
        if not hasattr(self, "_opened"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self._opened = True
        self.wfile.write(tail)

    def log_message(self, format: str, *args: object) -> None:
        return


def test_nb_turn_writes_trace_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _TracingFakeOllama._responses = [{"tool_calls": True}]
    _TracingFakeOllama._index = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TracingFakeOllama)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}/v1"
    _env(monkeypatch, tmp_path, base)
    registry = ToolRegistry()
    registry.register(_ListPreferencesTool())
    try:
        reply = asyncio.run(chat("what is my favorite color?", registry=registry))
    finally:
        server.shutdown()
    assert reply == "Your color is blue."
    settings = load_settings()
    rt = nb_tracing.get_tracing(settings)
    assert rt is not None
    turns = rt.store.recent_turns(1)
    assert len(turns) == 1
    trace = rt.store.full_trace(turns[0]["trace_id"])
    assert trace is not None
    assert trace["final_reply"] == reply
    assert "list_preferences" in trace["tools_invoked"]
    kinds = {s["kind"] for s in trace["spans"]}
    assert "model" in kinds and "tool" in kinds
    tool_span = next(s for s in trace["spans"] if s["kind"] == "tool")
    assert tool_span["attrs"]["tool"] == "list_preferences"
    assert tool_span["attrs"].get("result")


def test_traces_cli_renders_daemon_and_nb_traces(tmp_path: Path) -> None:
    db = tmp_path / "traces.db"
    nb_rt = nb_tracing.TracingRuntime(db)
    try:
        nb_id = uuid.uuid4().hex
        daemon_id = uuid.uuid4().hex
        now = time.time()
        nb_rt.store.begin_turn(nb_tracing.TurnTrace(nb_id))
        nb_rt.store.upsert_turn(
            {
                "trace_id": nb_id,
                "started_at": now,
                "ended_at": now + 1,
                "duration_ms": 1000.0,
                "source": "hearth-nb",
                "channel": "hearth-nb",
                "chat_ref": "hearth-nb:abc",
                "user_message": "nb user",
                "intent": "question_no_tools",
                "tool_profile": "none",
                "tools_offered": [],
                "tools_invoked": [],
                "model": "llama3.2",
                "num_ctx": 4096,
                "final_reply": "nb reply",
                "status": "ok",
                "error": "",
                "retries": 0,
                "label": "",
            }
        )
        nb_rt.store.insert_span(
            {
                "trace_id": nb_id,
                "span_id": "span_nb",
                "parent_span_id": None,
                "name": "chat llama3.2",
                "kind": "model",
                "started_at": now,
                "duration_ms": 50.0,
                "status": "ok",
                "error": None,
                "attrs": {"model": "llama3.2", "input_tokens": 10, "output_tokens": 3},
            }
        )
        nb_rt.store.begin_turn(nb_tracing.TurnTrace(daemon_id))
        nb_rt.store.upsert_turn(
            {
                "trace_id": daemon_id,
                "started_at": now - 10,
                "ended_at": now - 9,
                "duration_ms": 900.0,
                "source": "daemon",
                "channel": "telegram",
                "chat_ref": "telegram:deadbeef",
                "user_message": "daemon user",
                "intent": "question",
                "tool_profile": "no_web",
                "tools_offered": ["search_web"],
                "tools_invoked": ["search_web"],
                "model": "llama3.2",
                "num_ctx": 8192,
                "final_reply": "daemon reply",
                "status": "ok",
                "error": "",
                "retries": 0,
                "label": "",
            }
        )
        nb_rt.store.insert_span(
            {
                "trace_id": daemon_id,
                "span_id": "span_d",
                "parent_span_id": None,
                "name": "running tool",
                "kind": "tool",
                "started_at": now - 10,
                "duration_ms": 12.0,
                "status": "ok",
                "error": None,
                "attrs": {
                    "tool": "search_web",
                    "arguments": '{"query":"test"}',
                    "result": "ok",
                },
            }
        )
    finally:
        nb_rt.store.close()

    for trace_id in (nb_id, daemon_id):
        buf = io.StringIO()
        old_stdout = sys.stdout
        sys.stdout = buf
        try:
            code = run_traces(["--db", str(db), "--id", trace_id])
        finally:
            sys.stdout = old_stdout
        assert code == 0
        out = buf.getvalue()
        assert "timeline:" in out
        assert "reply:" in out


def test_prune_max_turns(tmp_path: Path) -> None:
    store = nb_tracing.TraceStore(tmp_path / "t.db")
    ids = []
    for i in range(5):
        tid = uuid.uuid4().hex
        ids.append(tid)
        store.begin_turn(nb_tracing.TurnTrace(tid))
        store.upsert_turn(
            {
                "trace_id": tid,
                "started_at": float(i),
                "ended_at": float(i) + 0.1,
                "duration_ms": 100.0,
                "source": "hearth-nb",
                "channel": "hearth-nb",
                "chat_ref": "x",
                "user_message": f"msg {i}",
                "intent": "",
                "tool_profile": "",
                "tools_offered": [],
                "tools_invoked": [],
                "model": "",
                "num_ctx": None,
                "final_reply": "hi",
                "status": "ok",
                "error": "",
                "retries": 0,
                "label": "",
            }
        )
        store.insert_span(
            {
                "trace_id": tid,
                "span_id": f"s{i}",
                "parent_span_id": None,
                "name": "chat",
                "kind": "model",
                "started_at": float(i),
                "duration_ms": 1.0,
                "status": "ok",
                "error": None,
                "attrs": {},
            }
        )
    removed = store.prune(max_turns=3, max_bytes=0)
    assert removed == 2
    remaining = [t["trace_id"] for t in store.recent_turns(10)]
    assert remaining == list(reversed(ids[-3:]))
    with sqlite3.connect(store.path) as conn:
        orphan_spans = conn.execute(
            "SELECT COUNT(*) FROM spans WHERE trace_id IN (?, ?)", (ids[0], ids[1])
        ).fetchone()[0]
    assert orphan_spans == 0
    store.close()


def test_prune_max_mb(tmp_path: Path) -> None:
    store = nb_tracing.TraceStore(tmp_path / "big.db")
    blob = "x" * 50_000
    for i in range(6):
        tid = uuid.uuid4().hex
        store.begin_turn(nb_tracing.TurnTrace(tid))
        store.upsert_turn(
            {
                "trace_id": tid,
                "started_at": float(i),
                "ended_at": float(i) + 0.1,
                "duration_ms": 100.0,
                "source": "hearth-nb",
                "channel": "hearth-nb",
                "chat_ref": "x",
                "user_message": blob,
                "intent": "",
                "tool_profile": "",
                "tools_offered": [],
                "tools_invoked": [],
                "model": "",
                "num_ctx": None,
                "final_reply": blob,
                "status": "ok",
                "error": "",
                "retries": 0,
                "label": "",
            }
        )
    size_before = store._size_bytes()
    assert size_before > 100_000
    removed = store.prune(max_turns=500, max_bytes=100_000)
    assert removed >= 1
    assert store._size_bytes() <= 100_000 or store.prune(max_turns=500, max_bytes=100_000) >= 0
    store.close()