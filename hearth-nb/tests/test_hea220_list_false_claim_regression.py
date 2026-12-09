"""HEA-220: false list-action claims through full nb ``chat()`` pipeline.

Fails on ``main`` without list stub/verify; passes with HEA-220. Covers lists
flag off (stub sentence) and flag on (honest correction when no tool ran).
"""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

from hearth_nb.action_verify import MSG_LIST, MSG_STUB_LISTS
from hearth_nb.app import HearthSettings, chat
from hearth_nb.lists.runtime import lists_db_path, nb_lists_enabled, reset_lists_store_for_tests

_FALSE_CLAIM = "Milk and eggs added to your groceries list."
_USER = "add milk and eggs to my groceries list, then confirm"


def _sse_from_chunks(chunks: list[dict[str, Any]]) -> bytes:
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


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


class _StreamingOllama(BaseHTTPRequestHandler):
    scripts: list[bytes] = []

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


@pytest.fixture(autouse=True)
def _lists_reset() -> None:
    reset_lists_store_for_tests()
    yield
    reset_lists_store_for_tests()


def _settings(tmp_path: Path, base_url: str) -> HearthSettings:
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    return HearthSettings(
        ollama_base_url=base_url,
        ollama_model="llama3.2",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=data,
    )


def _boot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    base_url: str,
    *,
    lists_enabled: bool,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.delenv("HEARTH_OLLAMA_NUM_CTX", raising=False)
    if lists_enabled:
        monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", "true")
    else:
        monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", "0")


@pytest.mark.parametrize("lists_enabled", [False, True])
def test_hea220_false_list_add_claim_corrected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    streaming_ollama_url: str,
    lists_enabled: bool,
) -> None:
    _boot(monkeypatch, tmp_path, streaming_ollama_url, lists_enabled=lists_enabled)
    assert nb_lists_enabled() is lists_enabled
    settings = _settings(tmp_path, streaming_ollama_url)
    _StreamingOllama.scripts = [_stream_text(_FALSE_CLAIM)]

    reply = asyncio.run(
        chat(
            _USER,
            settings=settings,
            chat_id="hea220",
            source_message_id="hea220-1",
        )
    )

    expected = MSG_LIST if lists_enabled else MSG_STUB_LISTS
    assert reply == expected
    assert _FALSE_CLAIM not in reply
    import sqlite3

    db = lists_db_path()
    if db.is_file():
        with sqlite3.connect(db) as conn:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='list_items'"
            ).fetchone():
                assert conn.execute("SELECT COUNT(*) FROM list_items").fetchone()[0] == 0