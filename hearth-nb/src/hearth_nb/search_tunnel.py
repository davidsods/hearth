"""Per-call CONNECT forwarder for ddgs search (HEA-172).

ddgs uses primp, which has no ``close()``. Measured on macOS (Dec 12, primp 2.0.2):
dropping a primp client leaves its pooled keep-alive socket open for minutes, so a
search socket can outlive the search_web span and FAIL egress as unattributed.

``SearchTunnel`` gives primp a loopback proxy for one search call. Hearth opens
every upstream socket itself, only to the declared search hosts on port 443, and
closes all of them when the call ends, inside the tool span. Upstream connects run
with the caller's contextvars, so the audit hook still tags them with the call id.
"""

from __future__ import annotations

import contextvars
import logging
import os
import socket
import threading
from collections.abc import Iterable

logger = logging.getLogger(__name__)

_MAX_HEAD_BYTES = 8192
_CONNECT_TIMEOUT_S = 10.0
_PUMP_CHUNK = 65536


def _log_tunnel_port(port: int) -> None:
    """Record this tunnel's loopback port so egress summarize can tell its sockets apart.

    primp keeps its client socket to the tunnel in CLOSE_WAIT after the tunnel closes
    (measured live, Dec 12). That socket is loopback-only and carries nothing, but the
    sampler still sees it after the span ends.
    """
    try:
        from hearth_nb.egress_logger import append_egress_record

        append_egress_record({"kind": "loopback_tunnel", "pid": os.getpid(), "port": int(port)})
    except Exception:  # noqa: BLE001 - logging must never break a search
        logger.debug("search tunnel port not logged", exc_info=True)


class SearchTunnel:
    """Loopback HTTP CONNECT proxy that only reaches ``allowed_hosts``.

    Use as a context manager; ``url`` is the proxy URL for the HTTP client. On exit
    every client and upstream socket is shut down and closed.
    """

    def __init__(
        self,
        allowed_hosts: Iterable[str],
        *,
        allowed_ports: Iterable[int] = (443,),
    ) -> None:
        self._allowed_hosts = frozenset(h.strip().lower().rstrip(".") for h in allowed_hosts)
        self._allowed_ports = frozenset(int(p) for p in allowed_ports)
        self._listener: socket.socket | None = None
        self._sockets: set[socket.socket] = set()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._ctx: contextvars.Context | None = None
        self.refused: list[str] = []
        self.upstream_opened = 0

    @property
    def url(self) -> str:
        if self._listener is None:
            raise RuntimeError("SearchTunnel is not open")
        host, port = self._listener.getsockname()[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> SearchTunnel:
        self._ctx = contextvars.copy_context()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(16)
        self._listener = listener
        _log_tunnel_port(listener.getsockname()[1])
        self._start(self._accept_loop)
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._closed.set()
        with self._lock:
            sockets = list(self._sockets)
            self._sockets.clear()
            listener, self._listener = self._listener, None
        if listener is not None:
            _close(listener)
        for sock in sockets:
            _close(sock)
        for thread in list(self._threads):
            if thread is not threading.current_thread():
                thread.join(timeout=2.0)

    # -- internals -------------------------------------------------------------

    def _start(self, target, *args) -> None:
        ctx = self._ctx.copy() if self._ctx is not None else contextvars.copy_context()
        thread = threading.Thread(
            target=ctx.run, args=(target, *args), name="hearth-search-tunnel", daemon=True
        )
        self._threads.append(thread)
        thread.start()

    def _track(self, sock: socket.socket) -> bool:
        with self._lock:
            if self._closed.is_set():
                return False
            self._sockets.add(sock)
            return True

    def _accept_loop(self) -> None:
        listener = self._listener
        while listener is not None and not self._closed.is_set():
            try:
                client, _addr = listener.accept()
            except OSError:
                return
            if not self._track(client):
                _close(client)
                return
            self._start(self._serve, client)

    def _serve(self, client: socket.socket) -> None:
        try:
            head = _read_head(client)
            target = _parse_connect(head)
            if target is None:
                client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\n\r\n")
                _close(client)
                return
            host, port = target
            if host not in self._allowed_hosts or port not in self._allowed_ports:
                self.refused.append(f"{host}:{port}")
                logger.warning("search tunnel refused %s:%s (not a declared search host)", host, port)
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                _close(client)
                return
            upstream = socket.create_connection((host, port), timeout=_CONNECT_TIMEOUT_S)
            upstream.settimeout(None)
            if not self._track(upstream):
                _close(upstream)
                _close(client)
                return
            self.upstream_opened += 1
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        except OSError:
            _close(client)
            return
        self._start(_pump, upstream, client)
        _pump(client, upstream)


def _read_head(sock: socket.socket) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(1024)
        if not chunk:
            break
        data += chunk
        if len(data) > _MAX_HEAD_BYTES:
            break
    return data.split(b"\r\n\r\n", 1)[0]


def _parse_connect(head: bytes) -> tuple[str, int] | None:
    try:
        line = head.split(b"\r\n", 1)[0].decode("ascii")
    except UnicodeDecodeError:
        return None
    parts = line.split()
    if len(parts) != 3 or parts[0].upper() != "CONNECT":
        return None
    host, sep, port_s = parts[1].rpartition(":")
    if not sep or not port_s.isdigit():
        return None
    host = host.strip("[]").lower().rstrip(".")
    return (host, int(port_s)) if host else None


def _pump(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            chunk = src.recv(_PUMP_CHUNK)
            if not chunk:
                break
            dst.sendall(chunk)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _close(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass
