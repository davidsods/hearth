"""Hermetic hearth-nb chat: fake Ollama, loopback only, no ~/.nanobot."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hearth_nb.app import TOOL_TURN_TEMPERATURE, chat, completion_max_tokens, current_turn, load_settings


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
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": "pong"}, "finish_reason": None}],
        }
        done = {
            "id": "chatcmpl-test",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "llama3.2",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }
        payload = f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(done)}\n\ndata: [DONE]\n\n".encode()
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


def _use_tmp_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    for name in ("HEARTH_OLLAMA_NUM_CTX", "HEARTH_OLLAMA_KEEP_ALIVE", "HEARTH_OLLAMA_MODEL"):
        monkeypatch.delenv(name, raising=False)
    return home


def test_chat_turn_sends_main_ollama_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ollama_url: str
) -> None:
    home = _use_tmp_home(monkeypatch, tmp_path, ollama_url)
    assert asyncio.run(chat("Say hi")) == "pong"
    body = _FakeOllama.bodies[0]
    assert body["temperature"] == TOOL_TURN_TEMPERATURE == 0.2
    assert body["max_tokens"] == completion_max_tokens(4096) == 2048
    assert body["keep_alive"] == "30m"
    assert body["options"]["num_ctx"] == 4096
    assert "tools" not in body
    assert current_turn() is not None and current_turn().tools_offered == []
    assert not (home / ".nanobot").exists()
    assert (tmp_path / "data" / "nb").is_dir()


def test_non_loopback_base_url_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    for url in ("https://api.openai.com/v1", "http://192.168.1.5:11434/v1", "http://10.0.0.2:11434/v1"):
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", url)
        with pytest.raises(ValueError, match="loopback"):
            load_settings()


def test_nothing_created_under_nanobot_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ollama_url: str
) -> None:
    home = _use_tmp_home(monkeypatch, tmp_path, ollama_url)
    asyncio.run(chat("hello"))
    assert not (home / ".nanobot").exists()
