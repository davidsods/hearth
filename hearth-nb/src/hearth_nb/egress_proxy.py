"""Localhost HTTP CONNECT proxy for OS egress (HEA-242; stdlib only).

Runs **outside** ``sandbox-exec``. Dynamic host permits are held in-process and
granted only via an authenticated Unix-socket IPC API (see ``egress_proxy_client``).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import secrets
import select
import socket
import socketserver
import threading
from dataclasses import dataclass, field
from typing import Any

from hearth_nb.egress_hosts import normalize_egress_host
from hearth_nb.egress_proxy_permits import remove_legacy_permits_file
from hearth_nb.egress_proxy_policy import granted_hosts_for_channel_open
from hearth_nb.egress_proxy_policy import granted_hosts_for_tool_open
from hearth_nb.egress_proxy_policy import redirect_host_permitted
from hearth_nb.egress_proxy_resolve import vetted_upstream_peer
from hearth_nb.os_egress import baseline_infrastructure_hosts
from hearth_nb.os_egress import log_egress_blocked

_LOG = logging.getLogger(__name__)

_DEFAULT_PORT = 18443
_TOKEN_ENV = "HEARTH_NB_EGRESS_PROXY_TOKEN"
_SOCKET_ENV = "HEARTH_NB_EGRESS_PERMIT_SOCKET"
_HTTP_PORT_ENV = "HEARTH_NB_EGRESS_PROXY_ALLOW_HTTP"
_READ_CHUNK = 65_536
_STOCK_CREATE_CONNECTION = socket.create_connection

_registry: "PermitRegistry | None" = None
_registry_lock = threading.Lock()


@dataclass
class _SpanRecord:
    span_id: str
    kind: str
    name: str
    hosts: frozenset[str] = field(default_factory=frozenset)


class PermitRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._spans: dict[str, _SpanRecord] = {}
        self._host_refs: dict[str, int] = {}

    def clear(self) -> None:
        with self._lock:
            self._spans.clear()
            self._host_refs.clear()

    def active_dynamic_hosts(self) -> frozenset[str]:
        with self._lock:
            return frozenset(host for host, count in self._host_refs.items() if count > 0)

    def _add_hosts(self, hosts: frozenset[str]) -> None:
        for host in hosts:
            self._host_refs[host] = self._host_refs.get(host, 0) + 1

    def _remove_hosts(self, hosts: frozenset[str]) -> None:
        for host in hosts:
            count = self._host_refs.get(host, 0)
            if count <= 1:
                self._host_refs.pop(host, None)
            else:
                self._host_refs[host] = count - 1

    def open_tool(self, span_id: str, tool: str, requested: list[str]) -> bool:
        granted = granted_hosts_for_tool_open(tool, requested)
        if not granted:
            return False
        with self._lock:
            if span_id in self._spans:
                return False
            self._spans[span_id] = _SpanRecord(span_id, "tool", tool, granted)
            self._add_hosts(granted)
        return True

    def open_channel(self, span_id: str, channel: str, requested: list[str]) -> bool:
        granted = granted_hosts_for_channel_open(channel, requested)
        if not granted:
            return False
        with self._lock:
            if span_id in self._spans:
                return False
            self._spans[span_id] = _SpanRecord(span_id, "channel", channel, granted)
            self._add_hosts(granted)
        return True

    def close(self, span_id: str) -> bool:
        with self._lock:
            span = self._spans.pop(span_id, None)
            if span is None:
                return False
            self._remove_hosts(span.hosts)
        return True

    def redirect(self, span_id: str, host: str) -> bool:
        label = normalize_egress_host(host)
        if not label:
            return False
        with self._lock:
            span = self._spans.get(span_id)
            if span is None or span.kind != "tool":
                return False
            if not redirect_host_permitted(span.name, label):
                return False
            if label in span.hosts:
                return True
            updated = frozenset(set(span.hosts) | {label})
            self._spans[span_id] = _SpanRecord(span.span_id, span.kind, span.name, updated)
            self._add_hosts(frozenset({label}))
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


def effective_allowlist_hosts() -> frozenset[str]:
    return baseline_infrastructure_hosts() | _get_registry().active_dynamic_hosts()


def proxy_destination_allowed(hostname: str, port: int) -> bool:
    label = normalize_egress_host(hostname)
    if not label:
        return False
    if int(port) not in _allowed_connect_ports():
        return False
    return label in effective_allowlist_hosts()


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


def _upstream_connect(hostname: str, port: int) -> socket.socket:
    peer = vetted_upstream_peer(hostname, port)
    if peer is None:
        raise OSError(f"no vetted address for {hostname!r}")
    return _STOCK_CREATE_CONNECTION(peer, timeout=15.0)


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
        while True:
            readable, _, errors = select.select(pair, [], pair, 60.0)
            if errors or not readable:
                break
            for sock in readable:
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
            if not proxy_destination_allowed(host, port):
                log_egress_blocked(
                    host=normalize_egress_host(host),
                    port=port,
                    layer="proxy",
                    detail=f"CONNECT denied for {host}:{port}",
                )
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                return
            try:
                remote = _upstream_connect(host, port)
            except OSError as exc:
                log_egress_blocked(
                    host=normalize_egress_host(host),
                    port=port,
                    layer="proxy",
                    detail=f"upstream connect failed: {exc}",
                )
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                return
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            _relay_sockets(client, remote, left_prefetch=prefetch)
        except Exception as exc:
            _LOG.debug("CONNECT handler error: %s", exc)
            try:
                client.sendall(b"HTTP/1.1 500 Internal Server Error\r\nConnection: close\r\n\r\n")
            except OSError:
                pass


class ThreadingTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def _expected_token() -> str:
    return os.environ.get(_TOKEN_ENV, "").strip()


def _handle_permit_request(payload: dict[str, Any]) -> dict[str, object]:
    token = str(payload.get("token") or "")
    expected = _expected_token()
    if not expected or not secrets.compare_digest(token, expected):
        return {"ok": False, "error": "unauthorized"}
    op = str(payload.get("op") or "")
    registry = _get_registry()
    span_id = str(payload.get("span_id") or "")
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
        try:
            data = b""
            while b"\n" not in data and len(data) < 65_536:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            line = data.split(b"\n", 1)[0]
            payload = json.loads(line.decode("utf-8"))
            if not isinstance(payload, dict):
                response = {"ok": False, "error": "bad request"}
            else:
                response = _handle_permit_request(payload)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            response = {"ok": False, "error": "bad request"}
        try:
            conn.sendall((json.dumps(response, separators=(",", ":")) + "\n").encode("utf-8"))
        except OSError:
            pass
        finally:
            conn.close()


def permit_socket_sbpl_rule(path: str) -> str:
    return (
        '(allow network-outbound (remote unix-socket '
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
    if not path or not _expected_token():
        return None
    remove_legacy_permits_file()
    _get_registry().clear()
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