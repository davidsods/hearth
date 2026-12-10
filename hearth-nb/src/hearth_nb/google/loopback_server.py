"""Loopback OAuth callback server on 127.0.0.1 ephemeral port (HEA-258)."""

from __future__ import annotations

import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Callable

from hearth_nb.google.pkce import state_matches

_LOOPBACK_TIMEOUT_SEC = 300


class LoopbackOAuthError(RuntimeError):
    pass


class _LoopbackServer(HTTPServer):
    def __init__(self, expected_state: str) -> None:
        self.expected_state = expected_state
        self._served = False
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._code: str | None = None
        self._error: Exception | None = None
        super().__init__(("127.0.0.1", 0), _CallbackHandler)
        self.socket.setsockopt(__import__("socket").SOL_SOCKET, __import__("socket").SO_REUSEADDR, 1)

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{int(self.server_address[1])}/"

    def _notify_code(self, code: str) -> None:
        with self._lock:
            self._code = code
            self._done.set()

    def _notify_error(self, exc: Exception) -> None:
        with self._lock:
            self._error = exc
            self._done.set()

    def wait_for_code(self, *, timeout_sec: int = _LOOPBACK_TIMEOUT_SEC) -> str:
        if not self._done.wait(timeout=timeout_sec):
            raise LoopbackOAuthError("timeout")
        with self._lock:
            if self._error is not None:
                raise self._error
            if not self._code:
                raise LoopbackOAuthError("missing_code")
            return self._code


class _CallbackHandler(BaseHTTPRequestHandler):
    server_version = "HearthGoogleOAuth/1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A003
        return

    def do_GET(self) -> None:  # noqa: N802
        server: _LoopbackServer = self.server  # type: ignore[assignment]
        if server._served:
            self.send_response(400)
            self.end_headers()
            return
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        code = qs.get("code", [None])[0]
        state = qs.get("state", [None])[0]
        if not code or not state_matches(server.expected_state, state):
            body = b"Authorization failed."
            self.send_response(400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            server._notify_error(LoopbackOAuthError("invalid_callback"))
            return
        body = b"Google connected. You can close this tab and return to Hearth."
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        server._served = True
        server._notify_code(str(code))


def run_loopback_server(
    expected_state: str,
    *,
    on_listening: Callable[[str], None] | None = None,
) -> _LoopbackServer:
    server = _LoopbackServer(expected_state)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    if on_listening:
        on_listening(server.redirect_uri)
    return server