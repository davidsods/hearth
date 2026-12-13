"""HEA-172: search sockets close before search_web returns.

primp (under ddgs) has no close() and keeps pooled sockets open after the client is
dropped, so a search socket outlived its span and FAILed egress. SearchTunnel owns
every upstream socket for one call and closes them all on exit.
"""

from __future__ import annotations

import socket
import threading
import time

import pytest

from hearth_nb import web_search_runtime as runtime
from hearth_nb.egress_policy import current_tool_call_id
from hearth_nb.search_tunnel import SearchTunnel

_REAL_CREATE_CONNECTION = socket.create_connection


class _KeepAliveServer:
    """Plain TCP 'upstream' that answers once and keeps the connection open."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        self.open = 0
        self.call_ids: list[str | None] = []
        self._lock = threading.Lock()
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        with self._lock:
            self.open += 1
        try:
            while True:
                data = conn.recv(4096)
                if not data:
                    break
                conn.sendall(b"pong:" + data)
        except OSError:
            pass
        finally:
            with self._lock:
                self.open -= 1
            conn.close()

    def close(self) -> None:
        self.sock.close()


def _connect_through(tunnel_url: str, target: str) -> tuple[socket.socket, bytes]:
    host, port = tunnel_url.removeprefix("http://").split(":")
    client = _REAL_CREATE_CONNECTION((host, int(port)), timeout=5)
    client.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    reply = b""
    while b"\r\n\r\n" not in reply:
        chunk = client.recv(1024)
        if not chunk:
            break
        reply += chunk
    return client, reply


def _wait(cond, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def test_upstream_socket_closes_when_tunnel_exits() -> None:
    upstream = _KeepAliveServer()
    try:
        with SearchTunnel({"127.0.0.1"}, allowed_ports={upstream.port}) as tunnel:
            client, reply = _connect_through(tunnel.url, f"127.0.0.1:{upstream.port}")
            assert reply.startswith(b"HTTP/1.1 200")
            client.sendall(b"ping")
            assert client.recv(64) == b"pong:ping"
            assert upstream.open == 1
            # The HTTP client keeps its side open (as primp's pool does).
        assert _wait(lambda: upstream.open == 0), "upstream socket outlived the call"
        client.close()
    finally:
        upstream.close()


def test_undeclared_host_is_refused_without_connecting() -> None:
    upstream = _KeepAliveServer()
    try:
        with SearchTunnel({"search.brave.com"}) as tunnel:
            client, reply = _connect_through(tunnel.url, f"127.0.0.1:{upstream.port}")
            assert reply.startswith(b"HTTP/1.1 403")
            assert tunnel.upstream_opened == 0
            assert tunnel.refused == [f"127.0.0.1:{upstream.port}"]
            client.close()
        assert upstream.open == 0
    finally:
        upstream.close()


def test_non_connect_request_is_rejected() -> None:
    with SearchTunnel({"search.brave.com"}) as tunnel:
        host, port = tunnel.url.removeprefix("http://").split(":")
        client = socket.create_connection((host, int(port)), timeout=5)
        client.sendall(b"GET http://search.brave.com/ HTTP/1.1\r\n\r\n")
        assert client.recv(64).startswith(b"HTTP/1.1 405")
        client.close()


def test_upstream_connect_keeps_the_callers_tool_call_id(monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb import egress_policy

    seen: list[str | None] = []
    def spy(*args, **kwargs):
        seen.append(current_tool_call_id())
        return _REAL_CREATE_CONNECTION(*args, **kwargs)

    monkeypatch.setattr("hearth_nb.search_tunnel.socket.create_connection", spy)
    upstream = _KeepAliveServer()
    try:
        with egress_policy.tool_call_id_context() as call_id:
            with SearchTunnel({"127.0.0.1"}, allowed_ports={upstream.port}) as tunnel:
                client, reply = _connect_through(tunnel.url, f"127.0.0.1:{upstream.port}")
                assert reply.startswith(b"HTTP/1.1 200")
                client.close()
        assert seen == [call_id]
    finally:
        upstream.close()


def test_search_rotation_runs_through_a_tunnel_limited_to_search_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    class _DDGS:
        def __init__(self, *, timeout: int, proxy: str | None = None) -> None:
            seen["proxy"] = proxy

        def __enter__(self):
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def text(self, query: str, *, max_results: int, backend: str):
            return [{"href": "https://ok.test"}]

    created: list[SearchTunnel] = []
    real_enter = SearchTunnel.__enter__

    def track(self):
        created.append(self)
        return real_enter(self)

    monkeypatch.setattr(SearchTunnel, "__enter__", track)
    monkeypatch.setattr("ddgs.DDGS", _DDGS)
    monkeypatch.delenv("HEARTH_NB_EGRESS_PROXY_PORT", raising=False)
    monkeypatch.delenv("HEARTH_NB_TAVILY_ENABLED", raising=False)
    runtime._BACKEND_COOLDOWNS.clear()
    runtime._SESSION_BLOCKED_BACKENDS.clear()

    assert runtime.search_web_sync("hello") == "Search results:\nhttps://ok.test"
    assert len(created) == 1
    assert str(seen["proxy"]).startswith("http://127.0.0.1:")
    assert created[0]._allowed_hosts == frozenset(
        {"duckduckgo.com", "html.duckduckgo.com", "search.yahoo.com", "search.brave.com"}
    )
    assert created[0]._listener is None  # closed before search_web_sync returned


def test_sandbox_proxy_mode_keeps_existing_path(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    class _DDGS:
        def __init__(self, *, timeout: int, proxy: str | None = None) -> None:
            seen["proxy"] = proxy

        def __enter__(self):
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def text(self, query: str, *, max_results: int, backend: str):
            return [{"href": "https://ok.test"}]

    monkeypatch.setattr("ddgs.DDGS", _DDGS)
    monkeypatch.setenv("HEARTH_NB_EGRESS_PROXY_PORT", "18443")
    monkeypatch.delenv("HEARTH_NB_TAVILY_ENABLED", raising=False)
    runtime._BACKEND_COOLDOWNS.clear()
    runtime._SESSION_BLOCKED_BACKENDS.clear()
    assert runtime.search_web_sync("hello") == "Search results:\nhttps://ok.test"
    assert seen["proxy"] is None


def _write_rows(path, rows) -> None:
    import json

    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_tunnel_logs_its_loopback_port(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import os

    from hearth_nb import egress_logger

    log = tmp_path / "egress.jsonl"
    monkeypatch.setattr(egress_logger, "_log_path", None)
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    with SearchTunnel({"example.com"}) as tunnel:
        port = int(tunnel.url.rsplit(":", 1)[1])
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert {"kind": "loopback_tunnel", "pid": os.getpid(), "port": port}.items() <= rows[0].items()


def _span_rows(pid: int) -> list[dict]:
    return [
        {"kind": "tool", "phase": "start", "tool": "search_web", "tool_call_id": "c1",
         "pid": pid, "ts": "2026-12-13T04:08:00Z", "engine": "nb",
         "egress_hosts": ["duckduckgo.com"], "egress_resolved_ips": ["52.250.42.157"]},
        {"kind": "tool", "phase": "end", "tool": "search_web", "tool_call_id": "c1",
         "pid": pid, "ts": "2026-12-13T04:08:05Z", "engine": "nb"},
    ]


def _sampler(pid: int, host: str, port: int, local: str, ts: str) -> dict:
    return {"ts": ts, "host": host, "port": port, "resolved": host, "pid": pid,
            "source": "sampler", "engine": "nb", "local_endpoint": local}


def test_leftover_client_socket_to_closed_tunnel_passes(tmp_path) -> None:
    """Live Dec 12: primp's CLOSE_WAIT socket to the tunnel was sampled for 6 minutes."""
    from hearth_nb.egress_policy import summarize

    log = tmp_path / "egress.jsonl"
    _write_rows(log, [
        {"kind": "loopback_tunnel", "pid": 7, "port": 60767, "ts": "2026-12-13T04:08:00Z"},
        *_span_rows(7),
        _sampler(7, "127.0.0.1", 60767, "127.0.0.1:60778", "2026-12-13T04:08:02Z"),
        _sampler(7, "127.0.0.1", 60768, "127.0.0.1:60767", "2026-12-13T04:08:02Z"),
        _sampler(7, "127.0.0.1", 60767, "127.0.0.1:60778", "2026-12-13T04:14:05Z"),
    ])
    assert summarize(log) == 0


@pytest.mark.parametrize(
    "row",
    [
        # Real search socket still open after the span: must still FAIL.
        _sampler(7, "52.250.42.157", 443, "192.168.68.101:60769", "2026-12-13T04:14:05Z"),
        # Loopback, but not the tunnel's port.
        _sampler(7, "127.0.0.1", 9999, "127.0.0.1:60778", "2026-12-13T04:14:05Z"),
        # Tunnel port, but another process.
        _sampler(8, "127.0.0.1", 60767, "127.0.0.1:60778", "2026-12-13T04:14:05Z"),
        # Tunnel port as local end, but the peer is outside.
        _sampler(7, "52.250.42.157", 443, "127.0.0.1:60767", "2026-12-13T04:14:05Z"),
    ],
)
def test_only_loopback_sockets_of_the_tunnel_are_excused(tmp_path, row) -> None:
    from hearth_nb.egress_policy import summarize

    log = tmp_path / "egress.jsonl"
    _write_rows(log, [
        {"kind": "loopback_tunnel", "pid": 7, "port": 60767, "ts": "2026-12-13T04:08:00Z"},
        *_span_rows(7),
        row,
    ])
    assert summarize(log) == 1
