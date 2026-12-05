"""Hermetic turn routing: intent router + zero tools on the wire for tool_profile=none."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.app import chat, current_turn
from hearth_nb.intent_router import TurnIntent, classify_turn_intent
from hearth_nb.tool_prepare import offered_tools_for_user_turn
from hearth_nb.tools.web import ResearchWebPageTool, SearchWebTool
from hearth_nb.turn_policy import route_turn


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("Reply with exactly: ping", TurnIntent.EXACT_REPLY),
        ("What model are you running?", TurnIntent.IDENTITY),
        ("What is the capital of France?", TurnIntent.QUESTION_NO_TOOLS),
        ("Search the web for Paris weather", TurnIntent.WEB_RESEARCH),
    ],
)
def test_classify_turn_intent_samples(text: str, intent: TurnIntent) -> None:
    assert classify_turn_intent(text) == intent


def test_exact_reply_route_uses_tool_profile_none() -> None:
    route = route_turn("Reply with exactly: hello")
    assert route.tool_profile == "none"
    assert route.disable_tools


def test_web_search_offers_web_tools() -> None:
    names = offered_tools_for_user_turn(
        "Search the web for bears game score",
        ["search_web", "research_web_page", "save_preference"],
    )
    assert names == ["search_web", "research_web_page"]


class _FakeOllama(BaseHTTPRequestHandler):
    bodies: list[dict] = []

    def do_POST(self) -> None:  # noqa: N802
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        _FakeOllama.bodies.append(json.loads(raw))
        chunk = {
            "id": "chatcmpl-test",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "llama3.2",
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": "ok"},
                    "finish_reason": None,
                }
            ],
        }
        done = {
            "id": "chatcmpl-test",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "llama3.2",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }
        payload = (
            f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(done)}\n\ndata: [DONE]\n\n"
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.fixture
def ollama_url() -> str:
    _FakeOllama.bodies = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeOllama)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    finally:
        server.shutdown()


def _boot_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    for name in (
        "HEARTH_OLLAMA_NUM_CTX",
        "HEARTH_OLLAMA_KEEP_ALIVE",
        "HEARTH_OLLAMA_MODEL",
        "HEARTH_INSTALL_RAM_GB",
    ):
        monkeypatch.delenv(name, raising=False)


def _gate(tmp_path: Path) -> ApprovalGate:
    return ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))


def test_tool_profile_none_sends_zero_tool_definitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ollama_url: str
) -> None:
    """Factual chat routes tool_profile=none; Ollama body has no tools key."""
    _boot_env(monkeypatch, tmp_path, ollama_url)
    gate = _gate(tmp_path)
    pool = [SearchWebTool(), ResearchWebPageTool()]
    asyncio.run(
        chat(
            "What is the capital of France?",
            tool_pool=pool,
            approval_gate=gate,
        )
    )
    body = _FakeOllama.bodies[0]
    assert "tools" not in body
    trace = current_turn()
    assert trace is not None
    assert trace.tool_profile == "none"
    assert trace.turn_intent == TurnIntent.QUESTION_NO_TOOLS.value
    assert trace.tools_offered == []


def test_web_turn_advertises_search_web(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ollama_url: str
) -> None:
    _boot_env(monkeypatch, tmp_path, ollama_url)
    gate = _gate(tmp_path)
    pool = [SearchWebTool(), ResearchWebPageTool()]
    asyncio.run(
        chat(
            "Search the web for Paris weather",
            tool_pool=pool,
            approval_gate=gate,
        )
    )
    body = _FakeOllama.bodies[0]
    tools = body.get("tools") or []
    names = [
        (t.get("function") or {}).get("name") or t.get("name")
        for t in tools
        if isinstance(t, dict)
    ]
    assert "search_web" in names
    trace = current_turn()
    assert trace is not None
    assert trace.tool_profile == "all"
    assert sorted(trace.tools_offered or []) == ["research_web_page", "search_web"]