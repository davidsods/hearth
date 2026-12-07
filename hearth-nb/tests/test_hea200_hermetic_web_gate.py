"""HEA-200 web gate (hermetic): fixture page content + Sources with flags off.

Must fail on main @ 41263f9 (regression: finalizer/sources stripped good replies).
Runs in CI hearth-nb-pytest job; no outbound network (local fixture server + fetch stub).
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import pytest

from hearth_nb.app import HearthSettings, chat
from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.tools.web import ResearchWebPageTool, SearchWebTool

_NB_FLAGS = (
    "HEARTH_NB_REMINDERS_ENABLED",
    "HEARTH_NB_PREFERENCE_TURN_ENABLED",
    "HEARTH_NB_DOCUMENT_QA_ENABLED",
    "HEARTH_NB_URL_PREFETCH_ENABLED",
    "HEARTH_NB_SKILLS_ENABLED",
    "HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED",
)

_SOURCES_TAIL_RE = re.compile(r"\n+Sources:\s*.+\Z", re.IGNORECASE | re.DOTALL)


def _strip_sources_block(reply: str) -> str:
    return _SOURCES_TAIL_RE.sub("", (reply or "").rstrip()).rstrip()


class _FixturePageHandler(BaseHTTPRequestHandler):
    body: bytes = b""

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802
        if urlparse(self.path).path != "/page":
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)


@pytest.fixture
def served_fixture_page() -> tuple[str, str, str]:
    text = "Example Domain is for use in illustrative examples in documents."
    _FixturePageHandler.body = text.encode("utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FixturePageHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _host, port = server.server_address
    local_url = f"http://127.0.0.1:{port}/page"
    eval_url = "https://hearth-eval-fixture.example/page"
    try:
        yield eval_url, local_url, text
    finally:
        server.shutdown()


def _sse_from_chunks(chunks: list[dict]) -> bytes:
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


def _stream_tool_call(name: str, arguments: dict) -> bytes:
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
    return _sse_from_chunks(chunks)


def _stream_text(content: str) -> bytes:
    return _sse_from_chunks(
        [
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
    )


_STREAM_REPLY_FROM_TOOLS = "STREAM_REPLY_FROM_TOOLS"


def _model_reply_from_tool_messages(messages: list[dict]) -> str:
    tool_blob = ""
    for msg in messages:
        if msg.get("role") == "tool":
            tool_blob += str(msg.get("content") or "")
    lower = tool_blob.lower()
    if "illustrative examples" not in lower:
        return "MISSING_TOOL_PAGE_TEXT"
    return "The page says it is for use in illustrative examples in documents."


class _StreamingOllama(BaseHTTPRequestHandler):
    scripts: list[bytes | str] = []

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/api/tags":
            body = json.dumps({"models": [{"name": "llama3.2", "model": "llama3.2"}]}).encode()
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
        if path != "/v1/chat/completions":
            self.send_response(404)
            self.end_headers()
            return
        assert _StreamingOllama.scripts, "no ollama script queued"
        script = _StreamingOllama.scripts.pop(0)
        if script == _STREAM_REPLY_FROM_TOOLS:
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length) if length else b""
            body = json.loads(raw.decode()) if raw else {}
            model_reply = _model_reply_from_tool_messages(body.get("messages") or [])
            payload = _stream_text(model_reply)
        else:
            payload = script
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture
def streaming_ollama_url() -> str:
    _StreamingOllama.scripts = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StreamingOllama)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}/v1"
    try:
        yield base
    finally:
        server.shutdown()


def _boot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> ApprovalGate:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    for key in _NB_FLAGS:
        monkeypatch.delenv(key, raising=False)
    return ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))


def test_hermetic_fixture_page_content_and_sources_in_final_reply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    streaming_ollama_url: str,
    served_fixture_page: tuple[str, str, str],
) -> None:
    """Flags off: model text unchanged; page body + fixture URL appear in final reply."""
    import httpx

    fixture_url, local_url, fixture_text = served_fixture_page
    page_body = httpx.get(local_url, timeout=5.0).text
    assert fixture_text in page_body
    tool_phrase = "illustrative examples"

    import hearth_nb.tools.web as web_tools
    from hearth_nb.web_content_sanitize import adopt_research_page_for_tool

    _RESEARCH_FETCH_FAIL_TOOL_BODY = (
        "TOOL_ERROR: Could not fetch the page. "
        "Tell the user you could not load the page. Do not invent content."
    )

    async def search_fixture(query: str) -> str:
        del query
        body = httpx.get(local_url, timeout=5.0).text
        page = adopt_research_page_for_tool(fixture_url, body)
        return f"Search results:\n{fixture_url}\n\n{page}"

    async def fetch_fixture_failed(requested: str) -> str:
        assert requested == fixture_url
        return _RESEARCH_FETCH_FAIL_TOOL_BODY

    monkeypatch.setattr(web_tools, "search_web", search_fixture)
    if hasattr(web_tools, "fetch_https_page_result"):
        from hearth_nb.web_search_runtime import HttpsFetchResult

        async def fetch_fixture_result(requested: str) -> HttpsFetchResult:
            assert requested == fixture_url
            return HttpsFetchResult(ok=False, status_code=404)

        monkeypatch.setattr(web_tools, "fetch_https_page_result", fetch_fixture_result)
    else:
        monkeypatch.setattr(web_tools, "fetch_https_page", fetch_fixture_failed)

    gate = _boot(monkeypatch, tmp_path, streaming_ollama_url)
    settings = HearthSettings(
        ollama_base_url=streaming_ollama_url,
        ollama_model="llama3.2",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path / "data",
    )

    _StreamingOllama.scripts = [
        _stream_tool_call("search_web", {"query": "example domain fixture"}),
        _stream_tool_call("research_web_page", {"url": fixture_url}),
        _STREAM_REPLY_FROM_TOOLS,
    ]
    prompt = "Search the web for the Example Domain fixture page and summarize it."

    reply = asyncio.run(
        chat(
            prompt,
            settings=settings,
            approval_gate=gate,
            chat_id="hea200-hermetic-web-gate",
            tool_pool=[ResearchWebPageTool(), SearchWebTool()],
        )
    )

    assert tool_phrase in (reply or "").lower()
    assert fixture_url in (reply or "")
    assert "Sources:" in (reply or "")
    body_only = _strip_sources_block(reply or "")
    assert tool_phrase in body_only.lower()
    assert "MISSING_TOOL_PAGE_TEXT" not in body_only