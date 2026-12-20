"""Minimal fake Ollama (native /api/tags, /api/chat, OpenAI /v1/chat/completions)."""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from typing import Any
from urllib.parse import urlparse


@dataclass
class ChatScript:
    """Ordered responses for /v1/chat/completions (cycles on last entry)."""

    replies: list[dict[str, Any]]
    delay_seconds: float = 0.0
    status_code: int = 200
    hang_forever: bool = False


DEFAULT_INTENT_ROUTER_JSON = json.dumps(
    {"intent": "question_no_tools", "confidence": 0.9}
)

_DOCUMENT_EXCERPT = re.compile(
    r"^DOCUMENT_START_([0-9a-f]+)\nfilename: [^\n]*\npart: [^\n]*\n\n"
    r"(.*?)\nDOCUMENT_END_\1$",
    re.MULTILINE | re.DOTALL,
)


def document_quote_reply(request: dict[str, Any]) -> str:
    """Quote a document excerpt from the chat request received by fake Ollama."""
    for message in reversed(request.get("messages", [])):
        content = message.get("content")
        if message.get("role") == "user" and isinstance(content, str):
            excerpt = _DOCUMENT_EXCERPT.search(content)
            if excerpt and excerpt[2].strip():
                return f'The document says: "{excerpt[2].strip()}"'
    return "I could not find it in the part I read."


@dataclass
class FakeOllamaState:
    model_name: str
    chat_scripts: list[ChatScript] = field(default_factory=list)
    _script_index: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)
    chat_requests: list[dict[str, Any]] = field(default_factory=list)
    native_chat_requests: list[dict[str, Any]] = field(default_factory=list)
    intent_router_json: str = DEFAULT_INTENT_ROUTER_JSON
    recorded_reply: str | None = None
    quote_document: bool = False

    def set_chat_script(self, script: ChatScript) -> None:
        with self._lock:
            self.chat_scripts = [script]
            self._script_index = 0

    def push_chat_script(self, script: ChatScript) -> None:
        with self._lock:
            self.chat_scripts.append(script)

    def _next_script(self) -> ChatScript:
        with self._lock:
            if not self.chat_scripts:
                return ChatScript(replies=[{"content": "hermetic-ok"}])
            idx = min(self._script_index, len(self.chat_scripts) - 1)
            script = self.chat_scripts[idx]
            if self._script_index < len(self.chat_scripts) - 1:
                self._script_index += 1
            return script


class _ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


class FakeOllamaServer:
    def __init__(self, *, model_name: str = "hermetic-model") -> None:
        self.state = FakeOllamaState(model_name=model_name)
        self._httpd: HTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""
        self.native_url = ""

    def start(self) -> tuple[str, str]:
        state = self.state

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A003
                return

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length <= 0:
                    return {}
                raw = self.rfile.read(length)
                try:
                    return json.loads(raw.decode("utf-8"))
                except json.JSONDecodeError:
                    return {}

            def _send_json(self, payload: dict[str, Any], *, status: int = 200) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path == "/api/tags":
                    self._send_json(
                        {
                            "models": [
                                {"name": state.model_name, "model": state.model_name},
                            ]
                        }
                    )
                    return
                if path == "/api/version":
                    self._send_json({"version": "hermetic"})
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path == "/hermetic/recorded-reply":
                    body = self._read_json()
                    with state._lock:
                        raw = body.get("content")
                        state.recorded_reply = str(raw) if raw is not None else None
                        state.quote_document = body.get("quote_document") is True
                    self._send_json({"ok": True})
                    return
                if path == "/hermetic/router-intent":
                    # HEA-375: script the fake model router's answer for the next case.
                    body = self._read_json()
                    intent = body.get("intent")
                    with state._lock:
                        state.intent_router_json = (
                            json.dumps({"intent": str(intent), "confidence": 0.9})
                            if intent
                            else DEFAULT_INTENT_ROUTER_JSON
                        )
                    self._send_json({"ok": True})
                    return
                if path == "/api/chat":
                    body = self._read_json()
                    schema = body.get("format")
                    properties = schema.get("properties") if isinstance(schema, dict) else None
                    with state._lock:
                        state.native_chat_requests.append(body)
                        # Spreadsheet evals use native schema chat, not OpenAI chat.
                        content = state.intent_router_json
                        if isinstance(properties, dict) and "sheets" in properties and state.recorded_reply is not None:
                            content = state.recorded_reply
                    self._send_json(
                        {
                            "model": state.model_name,
                            "created_at": "1970-01-01T00:00:00Z",
                            "message": {"role": "assistant", "content": content},
                            "done": True,
                        }
                    )
                    return

                if path != "/v1/chat/completions":
                    self.send_response(404)
                    self.end_headers()
                    return

                body = self._read_json()
                with state._lock:
                    state.chat_requests.append(body)

                script = state._next_script()
                if script.hang_forever:
                    time.sleep(3600)
                    return

                if script.delay_seconds > 0:
                    time.sleep(script.delay_seconds)

                if script.status_code != 200:
                    self._send_json(
                        {"error": {"message": "fake ollama failure"}},
                        status=script.status_code,
                    )
                    return

                with state._lock:
                    recorded = state.recorded_reply
                    quote_document = state.quote_document
                if quote_document:
                    message = {"role": "assistant", "content": document_quote_reply(body)}
                elif recorded is not None:
                    message = {"role": "assistant", "content": recorded}
                else:
                    reply = script.replies[-1] if script.replies else {"content": "hermetic-ok"}
                    message = {"role": "assistant"}
                    if reply.get("tool_calls"):
                        message["content"] = None
                        message["tool_calls"] = reply["tool_calls"]
                    else:
                        message["content"] = reply.get("content", "hermetic-ok")

                if body.get("stream"):
                    chunks: list[dict[str, Any]] = []
                    if message.get("tool_calls"):
                        first = message["tool_calls"][0]
                        fn = first.get("function") or {}
                        name = str(fn.get("name") or "")
                        arguments = fn.get("arguments")
                        if not isinstance(arguments, str):
                            arguments = json.dumps(arguments or {})
                        chunks.append(
                            {
                                "id": "chatcmpl-hermetic",
                                "object": "chat.completion.chunk",
                                "created": int(time.time()),
                                "model": state.model_name,
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {
                                            "role": "assistant",
                                            "tool_calls": [
                                                {
                                                    "index": 0,
                                                    "id": first.get("id", "call_hermetic"),
                                                    "type": "function",
                                                    "function": {"name": name, "arguments": ""},
                                                }
                                            ],
                                        },
                                        "finish_reason": None,
                                    }
                                ],
                            }
                        )
                        chunks.append(
                            {
                                "id": "chatcmpl-hermetic",
                                "object": "chat.completion.chunk",
                                "created": int(time.time()),
                                "model": state.model_name,
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {
                                            "tool_calls": [
                                                {"index": 0, "function": {"arguments": arguments}}
                                            ]
                                        },
                                        "finish_reason": None,
                                    }
                                ],
                            }
                        )
                        chunks.append(
                            {
                                "id": "chatcmpl-hermetic",
                                "object": "chat.completion.chunk",
                                "created": int(time.time()),
                                "model": state.model_name,
                                "choices": [
                                    {"index": 0, "delta": {}, "finish_reason": "tool_calls"}
                                ],
                            }
                        )
                    else:
                        text = message.get("content") or ""
                        chunks.append(
                            {
                                "id": "chatcmpl-hermetic",
                                "object": "chat.completion.chunk",
                                "created": int(time.time()),
                                "model": state.model_name,
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {"role": "assistant", "content": text},
                                        "finish_reason": None,
                                    }
                                ],
                            }
                        )
                        chunks.append(
                            {
                                "id": "chatcmpl-hermetic",
                                "object": "chat.completion.chunk",
                                "created": int(time.time()),
                                "model": state.model_name,
                                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            }
                        )
                    payload = "".join(
                        f"data: {json.dumps(chunk)}\n\n" for chunk in chunks
                    ).encode() + b"data: [DONE]\n\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                self._send_json(
                    {
                        "id": "chatcmpl-hermetic",
                        "object": "chat.completion",
                        "created": int(time.time()),
                        "model": state.model_name,
                        "choices": [
                            {
                                "index": 0,
                                "message": message,
                                "finish_reason": "tool_calls"
                                if message.get("tool_calls")
                                else "stop",
                            }
                        ],
                    }
                )

        self._httpd = _ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.allow_reuse_address = True
        host, port = self._httpd.server_address
        self.base_url = f"http://{host}:{port}/v1"
        self.native_url = f"http://{host}:{port}"
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, name="fake-ollama", daemon=True
        )
        self._thread.start()
        return self.base_url, self.native_url

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
