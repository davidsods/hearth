"""Localhost HTTP CONNECT proxy for OS egress (HEA-242; stdlib only).

Runs **outside** ``sandbox-exec`` (started from ``hearth-nb-os-egress-wrap.sh``).
Sandboxed clients reach the internet only via this proxy on a loopback port.
"""

from __future__ import annotations

import argparse
import logging
import os
import select
import socket
import socketserver
import sys
import threading
from typing import BinaryIO

from hearth_nb.egress_hosts import normalize_egress_host
from hearth_nb.egress_proxy_permits import read_proxy_permit_hosts
from hearth_nb.os_egress import baseline_infrastructure_hosts
from hearth_nb.os_egress import log_egress_blocked

_LOG = logging.getLogger(__name__)

_DEFAULT_PORT = 18443
_ALLOWED_CONNECT_PORTS = frozenset({80, 443})
_READ_CHUNK = 65_536


def _upstream_connect(host: str, port: int) -> socket.socket:
    """Connect upstream bypassing the in-process egress socket guard (proxy sibling)."""
    try:
        from hearth_nb.egress_enforce import _orig_create_connection
    except ImportError:
        _orig_create_connection = None  # type: ignore[assignment]
    if _orig_create_connection is not None:
        return _orig_create_connection((host, port), timeout=15.0)
    return socket.create_connection((host, port), timeout=15.0)


def default_proxy_port() -> int:
    raw = os.environ.get("HEARTH_NB_EGRESS_PROXY_PORT", "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return _DEFAULT_PORT


def _effective_allowlist_hosts() -> frozenset[str]:
    return baseline_infrastructure_hosts() | read_proxy_permit_hosts()


def proxy_destination_allowed(host: str, port: int) -> bool:
    label = normalize_egress_host(host)
    if not label:
        return False
    if int(port) not in _ALLOWED_CONNECT_PORTS:
        return False
    return label in _effective_allowlist_hosts()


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


def _read_headers(reader: BinaryIO) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data and len(data) < 65_536:
        chunk = reader.read(4096)
        if not chunk:
            break
        data += chunk
    return data


def _relay_sockets(left: socket.socket, right: socket.socket) -> None:
    pair = [left, right]
    try:
        while True:
            readable, _, errors = select.select(pair, [], pair, 60.0)
            if errors:
                break
            if not readable:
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
        reader = client.makefile("rb", buffering=0)
        try:
            first_line_b = reader.readline()
            if not first_line_b:
                return
            first_line = first_line_b.decode("iso-8859-1", errors="replace")
            target = _parse_connect_target(first_line)
            if target is None:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                return
            host, port = target
            _read_headers(reader)
            if not proxy_destination_allowed(host, port):
                log_egress_blocked(
                    host=normalize_egress_host(host),
                    port=port,
                    layer="proxy",
                    detail=f"CONNECT denied for {host}:{port}",
                )
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                return
            remote: socket.socket | None = None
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
            reader.detach()
            _relay_sockets(client, remote)
        finally:
            try:
                reader.close()
            except Exception:
                pass


class ThreadingTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def serve_proxy(host: str = "127.0.0.1", port: int | None = None) -> ThreadingTCPServer:
    bind_port = int(port if port is not None else default_proxy_port())
    server = ThreadingTCPServer((host, bind_port), _ConnectProxyHandler)
    thread = threading.Thread(target=server.serve_forever, name="egress-proxy", daemon=True)
    thread.start()
    _LOG.info("egress proxy listening on %s:%s", host, bind_port)
    return server


def _cli_serve(args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    port = int(args.port)
    os.environ.setdefault("HEARTH_NB_EGRESS_PROXY_PORT", str(port))
    server = ThreadingTCPServer(("127.0.0.1", port), _ConnectProxyHandler)
    server.allow_reuse_address = True
    _LOG.info("egress proxy listening on 127.0.0.1:%s", port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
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