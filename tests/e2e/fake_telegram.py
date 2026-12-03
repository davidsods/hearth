"""Minimal in-process Telegram Bot API server for daemon E2E tests."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from typing import Any
from urllib.parse import parse_qs, urlparse


@dataclass
class SentMessage:
    chat_id: int
    text: str


@dataclass
class FakeTelegramState:
    bot_token: str
    updates: list[dict[str, Any]] = field(default_factory=list)
    sent_messages: list[SentMessage] = field(default_factory=list)
    _update_id: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _getupdates_waiters: list[threading.Event] = field(default_factory=list)

    def push_text(self, chat_id: int, text: str, *, user_id: int | None = None) -> int:
        with self._lock:
            self._update_id += 1
            uid = user_id if user_id is not None else chat_id
            update = {
                "update_id": self._update_id,
                "message": {
                    "message_id": self._update_id,
                    "date": int(time.time()),
                    "chat": {"id": chat_id, "type": "private"},
                    "from": {"id": uid, "is_bot": False, "first_name": "Test"},
                    "text": text,
                },
            }
            self.updates.append(update)
            for evt in list(self._getupdates_waiters):
                evt.set()
            return self._update_id

    def drain_sent(self) -> list[SentMessage]:
        with self._lock:
            out = list(self.sent_messages)
            self.sent_messages.clear()
            return out

    def pending_updates(self, offset: int) -> list[dict[str, Any]]:
        with self._lock:
            return [u for u in self.updates if u["update_id"] >= offset]


class _ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


class FakeTelegramServer:
    """Threaded HTTP server mimicking Telegram Bot API paths used by python-telegram-bot."""

    def __init__(self, bot_token: str) -> None:
        self.state = FakeTelegramState(bot_token=bot_token)
        self._httpd: HTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def start(self) -> str:
        state = self.state
        token = state.bot_token

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A003
                return

            def _read_body(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length <= 0:
                    return {}
                raw = self.rfile.read(length)
                text = raw.decode("utf-8")
                ctype = (self.headers.get("Content-Type") or "").lower()
                if "application/json" in ctype:
                    try:
                        parsed = json.loads(text)
                    except json.JSONDecodeError:
                        return {}
                    return parsed if isinstance(parsed, dict) else {}
                # python-telegram-bot posts url-encoded form bodies.
                if "=" in text:
                    flat: dict[str, Any] = {}
                    for key, values in parse_qs(text, keep_blank_values=True).items():
                        flat[key] = values[-1] if len(values) == 1 else values
                    return flat
                return {}

            def _send_json(self, payload: dict[str, Any], *, status: int = 200) -> None:
                body = json.dumps(payload).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except BrokenPipeError:
                    return

            def do_GET(self) -> None:  # noqa: N802
                self._dispatch()

            def do_POST(self) -> None:  # noqa: N802
                self._dispatch()

            def _dispatch(self) -> None:
                path = urlparse(self.path).path
                prefix = f"/bot{token}/"
                if not path.startswith(prefix):
                    self._send_json({"ok": False, "description": "not found"}, status=404)
                    return
                method = path[len(prefix) :]
                body = self._read_body()

                if method == "getMe":
                    self._send_json(
                        {
                            "ok": True,
                            "result": {
                                "id": 9_000_000_001,
                                "is_bot": True,
                                "first_name": "FakeHearthBot",
                                "username": "fake_hearth_e2e_bot",
                                "can_join_groups": False,
                                "can_read_all_group_messages": False,
                                "supports_inline_queries": False,
                            },
                        }
                    )
                    return

                if method in ("deleteWebhook", "close"):
                    self._send_json({"ok": True, "result": True})
                    return

                if method == "sendMessage":
                    chat_id = int(body.get("chat_id", 0))
                    text = str(body.get("text", ""))
                    with state._lock:
                        state.sent_messages.append(SentMessage(chat_id=chat_id, text=text))
                    self._send_json(
                        {
                            "ok": True,
                            "result": {
                                "message_id": len(state.sent_messages),
                                "date": int(time.time()),
                                "chat": {"id": chat_id, "type": "private"},
                                "text": text,
                            },
                        }
                    )
                    return

                if method == "getUpdates":
                    offset = int(body.get("offset", 0) or 0)
                    timeout = float(body.get("timeout", 0) or 0)
                    deadline = time.monotonic() + min(max(timeout, 0.0), 2.0)
                    while time.monotonic() < deadline:
                        with state._lock:
                            batch = [
                                u
                                for u in state.updates
                                if u["update_id"] >= (offset if offset else 0)
                            ]
                        if batch:
                            with state._lock:
                                delivered_ids = {u["update_id"] for u in batch}
                                state.updates = [
                                    u
                                    for u in state.updates
                                    if u["update_id"] not in delivered_ids
                                ]
                            self._send_json({"ok": True, "result": batch})
                            return
                        evt = threading.Event()
                        with state._lock:
                            state._getupdates_waiters.append(evt)
                        try:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                break
                            evt.wait(timeout=min(remaining, 0.5))
                        finally:
                            with state._lock:
                                if evt in state._getupdates_waiters:
                                    state._getupdates_waiters.remove(evt)
                    self._send_json({"ok": True, "result": []})
                    return

                self._send_json({"ok": True, "result": []})

        self._httpd = _ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.allow_reuse_address = True
        host, port = self._httpd.server_address
        self.base_url = f"http://{host}:{port}"
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, name="fake-telegram", daemon=True
        )
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None