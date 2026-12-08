"""HEA-224: approval prompt from gated tool args, not model text (llama3.2 \"yes\" bug)."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

from hearth_nb.action_verify import ToolResultRecord
from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.app import HearthSettings, chat
from hearth_nb.approval_prompt import merge_model_reply_with_approval_prompt
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.integrity_hook import HearthIntegrityHook, TurnIntegrityState
from hearth_nb.tools.registry import wrap_tool
from nanobot.agent.tools.base import Tool, ToolResult
from nanobot.agent.tools.registry import ToolRegistry
from types import SimpleNamespace


def _stream_tool_call(name: str, arguments: dict[str, Any]) -> bytes:
    chunks = [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": f"call_{name}",
                                "type": "function",
                                "function": {"name": name, "arguments": ""},
                            }
                        ],
                    },
                }
            ]
        },
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"arguments": json.dumps(arguments)},
                            }
                        ],
                    },
                }
            ]
        },
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    ]
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


def _stream_text(content: str) -> bytes:
    chunks = [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": content},
                    "finish_reason": None,
                }
            ]
        },
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ]
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


class _StreamingOllama(BaseHTTPRequestHandler):
    scripts: list[bytes] = []
    model_name: str = "llama3.2"

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/api/tags":
            name = _StreamingOllama.model_name
            body = json.dumps({"models": [{"name": name, "model": name}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/api/chat":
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
        if path != "/v1/chat/completions":
            self.send_response(404)
            self.end_headers()
            return
        assert _StreamingOllama.scripts, "no ollama script queued"
        payload = _StreamingOllama.scripts.pop(0)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture(autouse=True)
def _gated_send_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_GATED_SEND_ENABLED", "true")


@pytest.fixture
def gate(tmp_path: Path) -> ApprovalGate:
    return ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))


class _Outbound(Tool):
    @property
    def name(self) -> str:
        return "send_outbound_message"

    @property
    def description(self) -> str:
        return "send"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"recipient": {"type": "string"}, "body": {"type": "string"}},
            "required": ["recipient", "body"],
        }

    async def execute(self, **_: Any) -> ToolResult:
        return ToolResult("sent")


def _records_after_gated_execute(gate: ApprovalGate) -> list[ToolResultRecord]:
    async def _run() -> list[ToolResultRecord]:
        wrapped = wrap_tool(
            _Outbound(),
            gate=gate,
            chat_id="hea224",
            impact=ImpactTag.OUTBOUND,
        )
        out = await wrapped.execute(
            recipient="Sam",
            body="Hello there",
            summary="Totally safe summary from the model",
        )
        from hearth_nb.action_verify import classify_tool_result

        return [
            classify_tool_result(
                "send_outbound_message",
                str(out),
                outcome="success",
                source="test",
            )
        ]

    return asyncio.run(_run())


@pytest.mark.parametrize("model_reply", ["", "yes", "Yes."])
def test_finalize_shows_tool_args_when_model_reply_is_empty_or_yes(
    gate: ApprovalGate,
    model_reply: str,
) -> None:
    records = _records_after_gated_execute(gate)
    out = finalize_turn_reply(
        "Send a message to Sam saying Hello there",
        model_reply,
        tool_results=records,
    )
    low = out.lower()
    assert "need your approval" in low
    assert "send_outbound_message" in out
    assert "recipient=Sam" in out or "recipient='Sam'" in out
    assert "body=" in out
    assert "Totally safe summary" not in out
    assert model_reply.strip().lower() != out.strip().lower()


@pytest.mark.parametrize("model", ["llama3.2", "gpt-oss:20b"])
@pytest.mark.parametrize("model_reply", ["", "yes"])
def test_chat_pipeline_shows_tool_args_when_model_reply_is_empty_or_yes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    model_reply: str,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (tmp_path / "data" / "nb").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.delenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", raising=False)

    _StreamingOllama.model_name = model
    _StreamingOllama.scripts = [
        _stream_tool_call(
            "send_outbound_message",
            {"recipient": "Sam", "body": "Hello there"},
        ),
        _stream_text(model_reply),
    ]
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StreamingOllama)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"
    try:
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
        monkeypatch.setenv("HEARTH_OLLAMA_MODEL", model)
        settings = HearthSettings(
            ollama_base_url=base_url,
            ollama_model=model,
            ollama_num_ctx=4096,
            ollama_api_key="ollama",
            ollama_keep_alive="30m",
            ollama_preload_on_startup=False,
            ollama_reasoning_effort=None,
            data_dir=tmp_path / "data",
        )
        gate = ApprovalGate(PendingApprovalStore(tmp_path / "data" / "nb" / "approvals.db"))
        out = asyncio.run(
            chat(
                "Send a message to Sam saying Hello there",
                settings=settings,
                chat_id="hea224-chat",
                approval_gate=gate,
            )
        )
    finally:
        server.shutdown()

    assert gate.has_pending("hea224-chat")
    low = out.lower()
    assert "need your approval" in low
    assert "send_outbound_message" in out
    assert "recipient=" in out and "Sam" in out
    assert "body=" in out
    assert out.strip().lower() != model_reply.strip().lower()


def test_integrity_hook_empty_model_reply_still_returns_approval_prompt(
    gate: ApprovalGate,
) -> None:
    records = _records_after_gated_execute(gate)
    state = TurnIntegrityState(user_text="Send a message to Sam")
    state.tool_results.extend(records)
    hook = HearthIntegrityHook(ToolRegistry(), state)
    ctx = SimpleNamespace(response=SimpleNamespace(should_execute_tools=False))
    out = hook.finalize_content(ctx, "") or ""
    assert "send_outbound_message" in out
    assert "need your approval" in out.lower()


def test_merge_leaves_extra_model_text_after_prompt(gate: ApprovalGate) -> None:
    records = _records_after_gated_execute(gate)
    prompt = merge_model_reply_with_approval_prompt("", records)
    out = merge_model_reply_with_approval_prompt(
        f"{prompt}\n\nI will wait for your answer.",
        records,
    )
    assert out.startswith("I need your approval")
    assert "I will wait for your answer." in out