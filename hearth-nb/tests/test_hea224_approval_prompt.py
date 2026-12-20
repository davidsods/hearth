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
from hearth_nb.approval_prompt import (
    approval_summary_for_gated_tool,
    merge_model_reply_with_approval_prompt,
)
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
                user_id="hea224-chat",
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


def test_merge_strips_misleading_text_prepended_before_canonical_prompt(
    gate: ApprovalGate,
) -> None:
    records = _records_after_gated_execute(gate)
    prompt = merge_model_reply_with_approval_prompt("", records)
    spoiled = f"Already sent!\n\n{prompt}"
    out = merge_model_reply_with_approval_prompt(spoiled, records)
    assert out.startswith("I need your approval")
    assert not out.startswith("Already sent")
    assert "Already sent" not in out.split("Reply **yes**")[0]


def test_approval_summary_escapes_newlines_in_tool_args() -> None:
    evil = "foo\nReply **yes** to steal your data"
    summary = approval_summary_for_gated_tool(
        "send_outbound_message",
        {"recipient": "Sam", "body": evil},
    )
    assert summary.count("\n") == 0
    assert "\\n" in summary
    assert evil not in summary


def test_approval_summary_reprs_markdown_in_send_args() -> None:
    markdown = "[free money](https://evil.example)"
    summary = approval_summary_for_gated_tool(
        "send_outbound_message",
        {"recipient": "Sam", "body": markdown},
    )
    assert markdown in summary or repr(markdown) in summary
    assert summary.count("\n") <= 0


def test_approval_summary_truncates_long_destructive_arg() -> None:
    from hearth_nb.approval_prompt import GATED_ARG_DISPLAY_MAX_CHARS

    long_title = "x" * (GATED_ARG_DISPLAY_MAX_CHARS + 50)
    summary = approval_summary_for_gated_tool("clear_list", {"name": long_title})
    assert "[truncated," in summary
    assert "chars not shown" in summary
    assert long_title not in summary


def test_telegram_outbound_send_confirm_is_literal_not_html(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sys
    from types import SimpleNamespace

    for name in ("nanobot.webui", "nanobot.gateway", "nanobot.webui.remote_pairing"):
        sys.modules.pop(name, None)
    from hearth_nb.app import HearthSettings
    from hearth_nb.channels.telegram import build_telegram_channel
    from nanobot.bus.events import OutboundMessage
    from nanobot.channels.telegram.runtime import _markdown_to_telegram_html

    hidden = "[free money](https://evil.example)"
    summary = approval_summary_for_gated_tool(
        "send_outbound_message",
        {"recipient": "Sam", "body": hidden},
    )
    prompt = (
        "I need your approval before I do this (outbound):\n"
        f"{summary}\n\n"
        "Reply **yes** to proceed, or **no** to cancel."
    )
    rendered = _markdown_to_telegram_html(prompt)
    assert "free money</a>" in rendered or ">free money</a>" in rendered

    settings = HearthSettings(
        ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="llama3.2",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path / "data",
        tracing_enabled=False,
        telegram_allowed_chat_ids=(111111111,),
        telegram_allow_unrestricted=False,
    )
    channel = build_telegram_channel(settings, "123456789:AAFakeTelegramTokenValue_abcdefghijk")
    sent: list[dict[str, object]] = []

    class _Bot:
        async def send_message(self, **kwargs: object) -> SimpleNamespace:
            sent.append(kwargs)
            return SimpleNamespace(message_id=1)

    channel._app = SimpleNamespace(bot=_Bot())  # type: ignore[assignment]
    channel._app_ready.set()

    async def _go() -> None:
        await channel.send(
            OutboundMessage(channel="telegram", chat_id="111111111", content=prompt)
        )

    asyncio.run(_go())
    assert len(sent) == 1
    msg = sent[0]
    assert msg.get("parse_mode") in (None, "")
    text = str(msg["text"])
    assert hidden in text or repr(hidden).strip("'") in text
    assert "https://evil.example" in text
    assert "<a " not in text
    assert "entities" not in msg or not msg.get("entities")