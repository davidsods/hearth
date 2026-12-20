"""Localhost HTTP CONNECT proxy for OS egress (HEA-242; stdlib only).

Runs outside ``sandbox-exec`` and enforces static policy and revocable browser grants.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import selectors
import socket
import socketserver
import threading
import time
from base64 import b64decode
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from hearth_nb.egress_hosts import normalize_egress_host
from hearth_nb.egress_policy import is_model_provider_host
from hearth_nb.flags import nb_browser_actions_enabled
from hearth_nb.egress_proxy_permits import remove_legacy_permits_file
from hearth_nb.egress_proxy_policy import ConnectVerdict
from hearth_nb.egress_proxy_policy import evaluate_connect_destination
from hearth_nb.egress_proxy_policy import ipc_channel_span_valid
from hearth_nb.egress_proxy_policy import ipc_tool_span_valid
from hearth_nb.egress_proxy_handoff import install_handoff_secret
from hearth_nb.egress_proxy_peer import permit_ipc_handoff_authorized
from hearth_nb.egress_proxy_resolve import vetted_upstream_peer
from hearth_nb.egress_proxy_tls import parse_tls_client_hello_sni
from hearth_nb.egress_proxy_tls import verify_tunnel_client_identity
from hearth_nb.os_egress import log_egress_blocked
from hearth_nb.os_egress import log_egress_connect

_LOG = logging.getLogger(__name__)

_DEFAULT_PORT = 18443
_SOCKET_ENV = "HEARTH_NB_EGRESS_PERMIT_SOCKET"
_SPAN_TTL_ENV = "HEARTH_NB_EGRESS_PERMIT_SPAN_TTL_SEC"
_DEFAULT_SPAN_TTL_SEC = 120.0
_HTTP_PORT_ENV = "HEARTH_NB_EGRESS_PROXY_ALLOW_HTTP"
_READ_CHUNK = 65_536
_STOCK_CREATE_CONNECTION = socket.create_connection

_registry: "PermitRegistry | None" = None
_registry_lock = threading.Lock()


def _permit_span_ttl_sec() -> float:
    raw = os.environ.get(_SPAN_TTL_ENV, "").strip()
    if not raw:
        return _DEFAULT_SPAN_TTL_SEC
    try:
        ttl = float(raw)
    except ValueError:
        return _DEFAULT_SPAN_TTL_SEC
    return max(0.001, ttl)


@dataclass
class _SpanRecord:
    span_id: str
    kind: str
    name: str
    redirect_hosts: set[str]
    opened_at: float


class PermitRegistry:
    """Active spans for CONNECT attribution (not CONNECT authorization)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._spans: dict[str, _SpanRecord] = {}
        self._actions: dict[str, tuple[str, set[socket.socket], float]] = {}

    def clear(self) -> None:
        with self._lock:
            self._spans.clear()
            for token in tuple(self._actions):
                self._revoke(token)

    def expire_stale(self, *, now: float | None = None) -> int:
        moment = time.monotonic() if now is None else now
        ttl = _permit_span_ttl_sec()
        removed = 0
        with self._lock:
            expired = [
                span_id
                for span_id, span in self._spans.items()
                if moment - span.opened_at > ttl
            ]
            for span_id in expired:
                if self._spans.pop(span_id, None) is not None:
                    removed += 1
            removed += sum(self._revoke(token) for token, grant in tuple(self._actions.items()) if moment >= grant[2])
        return removed

    def has_active_span(self) -> bool:
        self.expire_stale()
        with self._lock:
            return bool(self._spans)

    def active_tool_names(self) -> frozenset[str]:
        with self._lock:
            return frozenset(
                span.name for span in self._spans.values() if span.kind == "tool"
            )

    def active_redirect_hosts(self, tool_names: frozenset[str]) -> frozenset[str]:
        self.expire_stale()
        with self._lock:
            hosts: set[str] = set()
            for span in self._spans.values():
                if span.kind == "tool" and span.name in tool_names:
                    hosts |= span.redirect_hosts
            return frozenset(hosts)

    def attribution_label(self) -> str | None:
        with self._lock:
            if not self._spans:
                return None
            span = next(iter(self._spans.values()))
            if span.kind == "tool":
                return f"tool:{span.name}"
            return f"channel:{span.name}"

    def open_tool(self, span_id: str, tool: str, _requested: list[str]) -> bool:
        if not ipc_tool_span_valid(tool):
            return False
        with self._lock:
            if span_id in self._spans:
                return False
            self._spans[span_id] = _SpanRecord(
                span_id, "tool", tool, set(), time.monotonic()
            )
        return True

    def open_channel(self, span_id: str, channel: str, _requested: list[str]) -> bool:
        if not ipc_channel_span_valid(channel):
            return False
        with self._lock:
            if span_id in self._spans:
                return False
            self._spans[span_id] = _SpanRecord(
                span_id, "channel", channel, set(), time.monotonic()
            )
        return True

    def open_browser_action(self, span_id: str, host: str) -> bool:
        host = normalize_egress_host(host)
        with self._lock:
            if (not nb_browser_actions_enabled() or not host or is_model_provider_host(host)
                    or len(span_id) != 64 or span_id in self._actions):
                return False
            self._actions[span_id] = host, set(), time.monotonic() + _permit_span_ttl_sec()
            return True

    def bind_action_socket(self, token: str, host: str, sock: socket.socket, peer: tuple[str, int] | None = None) -> bool:
        with self._lock:
            grant = self._actions.get(token)
            if not nb_browser_actions_enabled() or not grant or host != grant[0] or time.monotonic() >= grant[2]:
                return False
            if peer is not None:
                with suppress(BlockingIOError):
                    sock.connect(peer)  # Nonblocking, under the same lock as revoke.
            grant[1].add(sock)
            return True

    def _revoke(self, span_id: str) -> bool:
        grant = self._actions.pop(span_id, None)
        for sock in grant[1] if grant else ():
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()
        return grant is not None

    def close(self, span_id: str) -> bool:
        with self._lock:
            return self._revoke(span_id) or self._spans.pop(span_id, None) is not None

    def redirect(self, span_id: str, host: str) -> bool:
        label = normalize_egress_host(host)
        if not label:
            return False
        with self._lock:
            span = self._spans.get(span_id)
            if span is None:
                return False
            span.redirect_hosts.add(label)
            return True


def _get_registry() -> PermitRegistry:
    global _registry
    with _registry_lock:
        if _registry is None:
            _registry = PermitRegistry()
        return _registry


def _allowed_connect_ports() -> frozenset[int]:
    ports = {443}
    if os.environ.get(_HTTP_PORT_ENV, "").strip().lower() in {"1", "true", "yes", "on"}:
        ports.add(80)
    return frozenset(ports)


def default_proxy_port() -> int:
    raw = os.environ.get("HEARTH_NB_EGRESS_PROXY_PORT", "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return _DEFAULT_PORT


def evaluate_connect_for_proxy(hostname: str, port: int) -> ConnectVerdict:
    if int(port) not in _allowed_connect_ports():
        return ConnectVerdict(False, False, True, "bad-port")
    registry = _get_registry()
    registry.expire_stale()
    from hearth_nb.egress_proxy_policy import browser_redirect_tool_names
    from hearth_nb.egress_proxy_policy import research_redirect_tool_names

    return evaluate_connect_destination(
        hostname,
        has_active_span=registry.has_active_span(),
        research_redirect_hosts=registry.active_redirect_hosts(research_redirect_tool_names()),
        browser_redirect_hosts=registry.active_redirect_hosts(browser_redirect_tool_names()),
    )


def proxy_destination_allowed(hostname: str, port: int) -> bool:
    return evaluate_connect_for_proxy(hostname, port).allowed


def _parse_connect_target(request_line: str) -> tuple[str, int] | None:
    parts = request_line.strip().split()
    if len(parts) < 2 or parts[0].upper() != "CONNECT":
        return None
    authority = parts[1]
    if "@" in authority:
        authority = authority.rsplit("@", 1)[-1]
    host_part, _, port_text = authority.partition(":")
    if not host_part:
        return None
    try:
        port = int(port_text) if port_text else 443
    except ValueError:
        return None
    return host_part, port


def _read_http_headers(sock: socket.socket) -> tuple[bytes, bytes]:
    buf = b""
    while b"\r\n\r\n" not in buf and len(buf) < 65_536:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    if b"\r\n\r\n" not in buf:
        return buf, b""
    head, _, rest = buf.partition(b"\r\n\r\n")
    first_line = head.split(b"\r\n", 1)[0].decode("iso-8859-1", errors="replace")
    return head, rest


def _read_client_tunnel_bytes(
    client: socket.socket,
    prefetch: bytes,
    *,
    port: int,
    limit: int = 16_384,
    timeout: float = 5.0,
) -> bytes:
    buf = bytearray(prefetch[:limit])
    if len(buf) >= limit:
        return bytes(buf)
    deadline = time.monotonic() + timeout
    try:
        while len(buf) < limit and time.monotonic() < deadline:
            if int(port) == 443 and parse_tls_client_hello_sni(bytes(buf)):
                break
            if int(port) == 80 and b"\r\n\r\n" in buf:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            client.settimeout(remaining)
            chunk = client.recv(min(4096, limit - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
    except OSError:
        pass
    return bytes(buf)


def _upstream_connect(hostname: str, port: int, token: str = "") -> socket.socket:
    peer = vetted_upstream_peer(hostname, port)
    if peer is None:
        raise OSError(f"no vetted address for {hostname!r}")
    if not token:
        return _STOCK_CREATE_CONNECTION(peer, timeout=15.0)
    remote = socket.socket(socket.AF_INET6 if ":" in peer[0] else socket.AF_INET, socket.SOCK_STREAM)
    try:
        remote.setblocking(False)
        if (not _get_registry().bind_action_socket(token, normalize_egress_host(hostname), remote, peer)
                or not _selector_ready(remote, selectors.EVENT_WRITE, 15.0)
                or remote.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)):
            raise OSError("browser upstream unavailable")
        remote.settimeout(15)
        return remote
    except BaseException:
        remote.close()
        raise


_RELAY_CHECK_INTERVAL = 0.25
_RELAY_IDLE_TIMEOUT = 60.0


def _selector_ready(sock: socket.socket, events: int, timeout: float) -> bool:
    """Like select.select() on one socket, but without select()'s 1024 FD limit (HEA-352)."""
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as sel:
        try:
            sel.register(sock, events)
        except ValueError:
            return False  # already closed before registration (e.g. grant revocation); treat as interrupted
        while True:
            if sock.fileno() < 0:
                return False  # closed by another thread (e.g. grant revocation); select() failed with EBADF
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            # Wake periodically so a socket closed by another thread is noticed promptly.
            if sel.select(min(remaining, _RELAY_CHECK_INTERVAL)):
                return sock.fileno() >= 0


def _tcp_urgent_pending(sock: socket.socket) -> bool:
    """TCP urgent (out-of-band) data pending, which select() reported in its error list.

    Uses a non-blocking peek: MSG_DONTWAIT is ignored for MSG_OOB on a socket with a timeout, which would
    otherwise block the relay for that timeout."""
    timeout = sock.gettimeout()
    try:
        sock.setblocking(False)
        try:
            sock.recv(1, socket.MSG_OOB | socket.MSG_PEEK)
        except OSError:
            return False
        return True
    finally:
        sock.settimeout(timeout)


def _relay_interrupted(pair: list[socket.socket]) -> bool:
    """True if another thread closed a relay socket (e.g. browser grant revocation) or TCP urgent data is pending.

    kqueue/poll drop closed descriptors silently and do not report urgent data, unlike select()'s error list;
    select() failed with EBADF as soon as a watched socket was closed, ending the relay."""
    for sock in pair:
        try:
            if sock.fileno() < 0:
                return True
            if sock.family in (socket.AF_INET, socket.AF_INET6) and _tcp_urgent_pending(sock):
                return True
        except OSError:
            return True  # socket unusable
    return False


def _relay_ready(
    sel: selectors.BaseSelector,
    pair: list[socket.socket],
    timeout: float,
) -> list[socket.socket] | None:
    """Readable relay sockets in ``pair`` order; [] on idle timeout; None if the relay must stop."""
    deadline = time.monotonic() + timeout
    while True:
        if _relay_interrupted(pair):
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return []
        # Wake periodically so a socket closed by another thread is noticed promptly.
        events = sel.select(min(remaining, _RELAY_CHECK_INTERVAL))
        if not events:
            continue  # slice elapsed or interrupted by a signal; re-check until the idle deadline
        readable: list[socket.socket] = []
        errored = False
        for key, mask in events:
            if mask & selectors.EVENT_READ:
                readable.append(key.fileobj)
            else:
                errored = True
        if _relay_interrupted(pair):
            return None
        ordered = [sock for sock in pair if sock in readable]
        if ordered:
            return ordered
        if errored:
            return None


def _relay_sockets(
    left: socket.socket,
    right: socket.socket,
    *,
    left_prefetch: bytes = b"",
) -> None:
    if left_prefetch:
        right.sendall(left_prefetch)
    pair = [left, right]
    try:
        with selectors.DefaultSelector() as sel:
            try:
                for registered in pair:
                    sel.register(registered, selectors.EVENT_READ)
            except ValueError:
                return  # a relay socket was already closed before registration; treat as interrupted
            while True:
                ready = _relay_ready(sel, pair, _RELAY_IDLE_TIMEOUT)
                if ready is None or not ready:
                    break
                for sock in ready:
                    other = right if sock is left else left
                    chunk = sock.recv(_READ_CHUNK)
                    if not chunk:
                        return
                    other.sendall(chunk)
    finally:
        for sock in pair:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()


class _ConnectProxyHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        client = self.request
        if not isinstance(client, socket.socket):
            return
        try:
            header_block, prefetch = _read_http_headers(client)
            if not header_block:
                return
            first_line = header_block.split(b"\r\n", 1)[0].decode(
                "iso-8859-1", errors="replace"
            )
            target = _parse_connect_target(first_line)
            if target is None:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                return
            host, port = target
            label = normalize_egress_host(host)
            auth = [line.partition(b":")[2].strip() for line in header_block.split(b"\r\n")[1:]
                    if line.partition(b":")[0].lower() == b"proxy-authorization"]
            token = ""
            if len(auth) == 1 and auth[0].startswith(b"Basic "):
                with suppress(ValueError):
                    token = b64decode(auth[0][6:], validate=True).decode("ascii").removeprefix("hearth:")
            verdict = evaluate_connect_for_proxy(host, port)
            if auth:
                verdict = ConnectVerdict(port == 443 and _get_registry().bind_action_socket(token, label, client), False, False, "browser-action")
            if not verdict.allowed:
                log_egress_blocked(
                    host=label,
                    port=port,
                    layer="proxy",
                    detail=f"CONNECT denied ({verdict.reason}) for {host}:{port}",
                )
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                return
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            client_bytes = _read_client_tunnel_bytes(client, prefetch, port=int(port))
            identity_ok, identity_reason = verify_tunnel_client_identity(
                client_bytes,
                authorized_host=label,
                port=int(port),
            )
            if not identity_ok:
                log_egress_blocked(
                    host=label,
                    port=port,
                    layer="proxy",
                    detail=f"CONNECT tunnel identity denied ({identity_reason}) for {host}:{port}",
                )
                try:
                    client.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return
            registry = _get_registry()
            attribution = "unattributed" if verdict.unattributed else (registry.attribution_label() or "attributed")
            log_egress_connect(
                host=label,
                port=port,
                attribution=attribution,
                reason=verdict.reason,
            )
            try:
                remote = _upstream_connect(host, port, token)
            except OSError as exc:
                log_egress_blocked(
                    host=normalize_egress_host(host),
                    port=port,
                    layer="proxy",
                    detail=f"upstream connect failed: {exc}",
                )
                return
            with remote:
                _relay_sockets(client, remote, left_prefetch=client_bytes)
        except Exception as exc:
            _LOG.debug("CONNECT handler error: %s", exc)
            try:
                client.sendall(b"HTTP/1.1 500 Internal Server Error\r\nConnection: close\r\n\r\n")
            except OSError:
                pass


class ThreadingTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def _handle_permit_request(payload: dict[str, Any], *, authenticated: bool) -> dict[str, object]:
    op = str(payload.get("op") or "")
    if op == "handoff":
        token = str(payload.get("token") or "")
        ok = permit_ipc_handoff_authorized(token)
        return {"ok": ok}
    if not authenticated:
        return {"ok": False, "error": "unauthorized"}
    registry = _get_registry()
    span_id = str(payload.get("span_id") or "")
    if op == "open_browser_action":
        return {"ok": registry.open_browser_action(span_id, str(payload.get("host") or ""))}
    if op == "open_tool":
        tool = str(payload.get("tool") or "")
        hosts = payload.get("hosts")
        if not isinstance(hosts, list):
            return {"ok": False, "error": "bad hosts"}
        ok = registry.open_tool(span_id, tool, [str(item) for item in hosts])
        return {"ok": ok}
    if op == "open_channel":
        channel = str(payload.get("channel") or "")
        hosts = payload.get("hosts")
        if not isinstance(hosts, list):
            return {"ok": False, "error": "bad hosts"}
        ok = registry.open_channel(span_id, channel, [str(item) for item in hosts])
        return {"ok": ok}
    if op == "close":
        return {"ok": registry.close(span_id)}
    if op == "redirect":
        host = str(payload.get("host") or "")
        return {"ok": registry.redirect(span_id, host)}
    return {"ok": False, "error": "unknown op"}


class _PermitUnixServer:
    def __init__(self, path: str) -> None:
        self._path = path
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def start(self) -> None:
        try:
            os.unlink(self._path)
        except FileNotFoundError:
            pass
        self._sock.bind(self._path)
        os.chmod(self._path, 0o600)
        self._sock.listen(32)
        self._thread = threading.Thread(target=self._serve, name="egress-permit-ipc", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        try:
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.connect(self._path)
            probe.close()
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass
        try:
            os.unlink(self._path)
        except FileNotFoundError:
            pass

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                self._sock.settimeout(1.0)
                conn, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    def _handle_client(self, conn: socket.socket) -> None:
        authenticated = False
        buffer = b""
        owned: set[str] = set()  # HEA-357: spans this connection opened; revoked on disconnect
        try:
            while True:
                while b"\n" not in buffer and len(buffer) < 65_536:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buffer += chunk
                if not buffer:
                    break
                if b"\n" not in buffer:
                    break
                line, _, buffer = buffer.partition(b"\n")
                try:
                    payload = json.loads(line.decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    conn.sendall(b'{"ok":false,"error":"bad request"}\n')
                    break
                if not isinstance(payload, dict):
                    conn.sendall(b'{"ok":false,"error":"bad request"}\n')
                    break
                op = str(payload.get("op") or "")
                if not authenticated:
                    if op != "handoff":
                        log_egress_blocked(
                            host="permit-ipc",
                            port=0,
                            layer="proxy",
                            detail="permit IPC rejected connection without handoff",
                        )
                        conn.sendall(b'{"ok":false,"error":"handoff required"}\n')
                        break
                    response = _handle_permit_request(payload, authenticated=False)
                    if response.get("ok"):
                        authenticated = True
                    else:
                        log_egress_blocked(
                            host="permit-ipc",
                            port=0,
                            layer="proxy",
                            detail="permit IPC rejected invalid handoff token",
                        )
                        conn.sendall(
                            (json.dumps(response, separators=(",", ":")) + "\n").encode(
                                "utf-8"
                            )
                        )
                        break
                else:
                    response = _handle_permit_request(payload, authenticated=True)
                    span_id = str(payload.get("span_id") or "")
                    if op == "close":
                        owned.discard(span_id)
                    elif op.startswith("open_") and response.get("ok"):
                        owned.add(span_id)
                req = payload.get("req")
                if isinstance(req, str) and len(req) <= 64:
                    response = {**response, "req": req}
                conn.sendall(
                    (json.dumps(response, separators=(",", ":")) + "\n").encode("utf-8")
                )
                if not authenticated:
                    break
        except OSError:
            pass
        finally:
            for span_id in owned:
                _get_registry().close(span_id)
            conn.close()


def permit_socket_sbpl_deny_rule(path: str) -> str:
    return (
        '(deny network-outbound (remote unix-socket '
        f'(path-literal "{path}")))'
    )


def serve_proxy(host: str = "127.0.0.1", port: int | None = None) -> ThreadingTCPServer:
    bind_port = int(port if port is not None else default_proxy_port())
    server = ThreadingTCPServer((host, bind_port), _ConnectProxyHandler)
    thread = threading.Thread(target=server.serve_forever, name="egress-proxy", daemon=True)
    thread.start()
    return server


def _start_permit_server() -> _PermitUnixServer | None:
    path = os.environ.get(_SOCKET_ENV, "").strip()
    if not path:
        return None
    remove_legacy_permits_file()
    _get_registry().clear()
    install_handoff_secret()
    server = _PermitUnixServer(path)
    server.start()
    return server


def _cli_serve(args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    port = int(args.port)
    os.environ.setdefault("HEARTH_NB_EGRESS_PROXY_PORT", str(port))
    permit_server = _start_permit_server()
    server = ThreadingTCPServer(("127.0.0.1", port), _ConnectProxyHandler)
    server.allow_reuse_address = True
    _LOG.info("egress proxy listening on 127.0.0.1:%s", port)
    if permit_server is not None:
        _LOG.info("egress permit IPC at %s", os.environ.get(_SOCKET_ENV, ""))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        if permit_server is not None:
            permit_server.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="hearth-nb localhost egress CONNECT proxy")
    sub = parser.add_subparsers(dest="command", required=True)
    serve_p = sub.add_parser("serve", help="Run CONNECT proxy until interrupted")
    serve_p.add_argument("--port", type=int, default=default_proxy_port())
    serve_p.set_defaults(func=_cli_serve)
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
