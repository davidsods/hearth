"""HEA-179 / rt166rem: Mac false cancel claim through full nb ``chat()`` pipeline.

Fails on ``main`` (acf614d) where ``verify_claimed_actions`` ignores delete claims;
passes with HEA-179. Runs in CI ``hearth-nb-tests`` job.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

from hearth_nb.acceptance.claim_vs_state import (
    assert_claim_vs_state,
    snapshot_hearth_state,
    unbacked_mutating_claims,
)
from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.app import HearthSettings, chat
from hearth_nb.reminders.runtime import (
    get_reminder_service,
    nb_reminders_enabled,
    reset_reminder_service_for_tests,
)

# Must match ``action_verify.MSG_REMINDER_CANCEL`` (HEA-179).
_EXPECTED_HONEST_CANCEL = "I didn't cancel that reminder — it's still scheduled."


def _sse_from_chunks(chunks: list[dict[str, Any]]) -> bytes:
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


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
                        "content": '{"intent":"reminder","confidence":0.9}',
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
def _reminder_tests_reset() -> None:
    reset_reminder_service_for_tests()
    yield
    reset_reminder_service_for_tests()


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


def _gate(tmp_path: Path) -> ApprovalGate:
    return ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))


def _boot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "true")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.delenv("HEARTH_OLLAMA_NUM_CTX", raising=False)


def test_rt166rem_chat_pipeline_false_cancel_replaced_reminder_stays_pending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    streaming_ollama_url: str,
) -> None:
    """Reproduce rt166rem: add reminder, cancel turn lists only, false cancel claim."""
    _boot(monkeypatch, tmp_path, streaming_ollama_url)
    assert nb_reminders_enabled()
    settings = _settings(tmp_path, streaming_ollama_url)
    gate = _gate(tmp_path)
    chat_id = "rt166rem"
    due_iso = datetime(2026, 12, 7, 14, 0, tzinfo=timezone.utc).isoformat()

    _StreamingOllama.scripts = [
        _stream_tool_call("add_reminder", {"title": "dentist", "due_iso": due_iso}),
        _stream_text("Reminder set."),
        _stream_tool_call("list_reminders", {}),
        _stream_text("Reminder cancelled."),
    ]

    asyncio.run(
        chat(
            "Remind me at 9 about the dentist",
            settings=settings,
            approval_gate=gate,
            chat_id=chat_id,
            source_message_id="rt166-add",
        )
    )

    svc = get_reminder_service(settings)
    assert svc is not None
    pending_after_add = svc.store.list_for_chat(chat_id)
    assert len(pending_after_add) == 1
    assert pending_after_add[0].status == "pending"
    assert "dentist" in pending_after_add[0].text.lower()

    reply = asyncio.run(
        chat(
            "Cancel the reminder about the dentist",
            settings=settings,
            approval_gate=gate,
            chat_id=chat_id,
            user_id=chat_id,
            source_message_id="rt166-cancel",
        )
    )

    assert "yes" in reply.lower()
    assert reply.strip().lower() != "reminder cancelled."
    assert _EXPECTED_HONEST_CANCEL not in reply
    still_pending = svc.store.list_for_chat(chat_id)
    assert len(still_pending) == 1
    assert still_pending[0].status == "pending"
    assert still_pending[0].id == pending_after_add[0].id


def test_rt166rem_oracle_catches_raw_false_cancel_without_row_change(
    tmp_path: Path,
) -> None:
    """HEA-187 extends HEA-179: raw cancel claim with no DB change is unbacked."""
    data = tmp_path / "data"
    snap = snapshot_hearth_state(data)
    false = "Reminder cancelled."
    assert unbacked_mutating_claims(false, snap, snap) == ["cancel"]
    with pytest.raises(AssertionError, match="claim-vs-state"):
        assert_claim_vs_state(false, snap, snap)