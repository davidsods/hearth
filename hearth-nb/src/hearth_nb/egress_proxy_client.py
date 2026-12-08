"""Daemon-side IPC to the egress CONNECT proxy (attribution only; HEA-242)."""

from __future__ import annotations

import json
import os
import socket
from collections.abc import Iterable

_SOCKET_ENV = "HEARTH_NB_EGRESS_PERMIT_SOCKET"
_FD_ENV = "HEARTH_NB_EGRESS_PERMIT_FD"


def permit_ipc_configured() -> bool:
    if _permit_fd() is not None:
        return True
    return bool(os.environ.get(_SOCKET_ENV, "").strip())


def _permit_fd() -> int | None:
    raw = os.environ.get(_FD_ENV, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def dup_permit_socket_to_fd(target_fd: int) -> None:
    """Connect to the permit socket path and dup the connection onto ``target_fd``."""
    path = os.environ.get(_SOCKET_ENV, "").strip()
    if not path:
        raise OSError("HEARTH_NB_EGRESS_PERMIT_SOCKET is not set")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(path)
        os.dup2(sock.fileno(), int(target_fd))
    finally:
        sock.close()


def _open_permit_socket() -> socket.socket | None:
    fd = _permit_fd()
    if fd is not None:
        return socket.socket(fileno=os.dup(fd))
    path = os.environ.get(_SOCKET_ENV, "").strip()
    if not path:
        return None
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(path)
    except OSError:
        sock.close()
        return None
    return sock


def _send(payload: dict[str, object]) -> bool:
    line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    sock = _open_permit_socket()
    if sock is None:
        return False
    try:
        sock.settimeout(2.0)
        sock.sendall(line)
        raw = sock.recv(4096)
    except OSError:
        return False
    finally:
        sock.close()
    if not raw:
        return False
    try:
        response = json.loads(raw.decode("utf-8").splitlines()[0])
    except (json.JSONDecodeError, UnicodeDecodeError):
        return False
    return bool(response.get("ok"))


def span_open_tool(span_id: str, tool: str, hosts: Iterable[str]) -> bool:
    return _send(
        {
            "op": "open_tool",
            "span_id": span_id,
            "tool": tool,
            "hosts": sorted(str(item) for item in hosts if str(item).strip()),
        }
    )


def span_open_channel(span_id: str, channel: str, hosts: Iterable[str]) -> bool:
    return _send(
        {
            "op": "open_channel",
            "span_id": span_id,
            "channel": channel,
            "hosts": sorted(str(item) for item in hosts if str(item).strip()),
        }
    )


def span_close(span_id: str) -> bool:
    return _send({"op": "close", "span_id": span_id})


def span_redirect(span_id: str, host: str) -> bool:
    return _send({"op": "redirect", "span_id": span_id, "host": host})


def request_redirect_host(span_id: str | None, host: str) -> bool:
    if not permit_ipc_configured():
        return True
    if not span_id:
        return False
    return span_redirect(span_id, host)