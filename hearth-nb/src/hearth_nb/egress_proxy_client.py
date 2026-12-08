"""Daemon-side IPC to the egress CONNECT proxy (attribution only; HEA-242)."""

from __future__ import annotations

import json
import os
import socket
from collections.abc import Iterable

_SOCKET_ENV = "HEARTH_NB_EGRESS_PERMIT_SOCKET"


def permit_ipc_configured() -> bool:
    return bool(os.environ.get(_SOCKET_ENV, "").strip())


def _send(payload: dict[str, object]) -> bool:
    path = os.environ.get(_SOCKET_ENV, "").strip()
    if not path:
        return False
    line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(2.0)
        sock.connect(path)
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