"""Daemon-side IPC to the egress CONNECT proxy (attribution only; HEA-242)."""

from __future__ import annotations

import json
import os
import socket
import threading
from collections.abc import Iterable
from contextlib import contextmanager

from hearth_nb.egress_proxy_handoff import HANDOFF_TOKEN_ENV as _HANDOFF_ENV

_SOCKET_ENV = "HEARTH_NB_EGRESS_PERMIT_SOCKET"
_FD_ENV = "HEARTH_NB_EGRESS_PERMIT_FD"

_send_lock = threading.Lock()
_path_stream: socket.socket | None = None
_inherited_stream_authenticated = False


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
    target = int(target_fd)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(path)
    if sock.fileno() == target:
        # Keep the connection open after return (launcher uses this fd for sandbox pass_fds).
        sock.detach()
        return
    os.dup2(sock.fileno(), target)
    sock.close()


def send_permit_ipc_line(sock: socket.socket, payload: dict[str, object]) -> dict[str, object]:
    line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    sock.sendall(line)
    req = payload.get("req")
    data = b""
    while True:
        while b"\n" not in data and len(data) < 65_536:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
        if not data:
            return {"ok": False}
        raw, _, data = data.partition(b"\n")
        try:
            response = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {"ok": False}
        if not isinstance(response, dict):
            return {"ok": False}
        # HEA-357: skip a late reply to an earlier timed-out request on this stream.
        if req is None or response.get("req", req) == req:
            return response


def perform_permit_ipc_handoff(sock: socket.socket, token: str) -> bool:
    response = send_permit_ipc_line(sock, {"op": "handoff", "token": token})
    return bool(response.get("ok"))


def permit_ipc_handoff_on_fd(fd: int, token: str) -> None:
    """Authenticate an already-connected permit socket on ``fd`` (launcher only)."""
    dup = os.dup(int(fd))
    sock = socket.socket(fileno=dup)
    try:
        if not perform_permit_ipc_handoff(sock, token):
            raise OSError("egress permit IPC handoff rejected")
    finally:
        sock.close()


def _inherited_fd_preauthenticated() -> bool:
    global _inherited_stream_authenticated
    if _inherited_stream_authenticated:
        return True
    if _permit_fd() is not None and not os.environ.get(_HANDOFF_ENV, "").strip():
        _inherited_stream_authenticated = True
        return True
    return False


def _handshake_path_stream(stream: socket.socket) -> bool:
    if _inherited_fd_preauthenticated():
        return True
    token = os.environ.get(_HANDOFF_ENV, "").strip()
    if not token:
        return False
    return perform_permit_ipc_handoff(stream, token)


def _open_path_stream() -> socket.socket | None:
    global _path_stream
    path = os.environ.get(_SOCKET_ENV, "").strip()
    if not path:
        return None
    if _path_stream is not None:
        return _path_stream
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(path)
    except OSError:
        sock.close()
        return None
    if not _handshake_path_stream(sock):
        sock.close()
        return None
    _path_stream = sock
    return _path_stream


def _borrow_ipc_socket() -> socket.socket | None:
    fd = _permit_fd()
    if fd is not None:
        if not _inherited_fd_preauthenticated():
            token = os.environ.get(_HANDOFF_ENV, "").strip()
            if not token:
                return None
            stream = socket.socket(fileno=fd)
            try:
                if not perform_permit_ipc_handoff(stream, token):
                    return None
            finally:
                stream.detach()
            global _inherited_stream_authenticated
            _inherited_stream_authenticated = True
        # HEA-357: wrap without os.dup so close IPC still works at the fd limit.
        return socket.socket(fileno=fd)
    return _open_path_stream()


def mark_inherited_permit_ipc_authenticated_for_tests() -> None:
    global _inherited_stream_authenticated
    _inherited_stream_authenticated = True


def reset_permit_ipc_client_for_tests() -> None:
    global _path_stream, _inherited_stream_authenticated
    if _path_stream is not None:
        try:
            _path_stream.close()
        except OSError:
            pass
    _path_stream = None
    _inherited_stream_authenticated = False


def _send(payload: dict[str, object]) -> bool:
    with _send_lock:
        try:
            sock = _borrow_ipc_socket()
        except OSError:
            return False
        if sock is None:
            return False
        try:
            sock.settimeout(2.0)
            response = send_permit_ipc_line(sock, {**payload, "req": os.urandom(8).hex()})
        except OSError:
            return False
        finally:
            if sock is not _path_stream:
                sock.detach()  # borrowed inherited fd; never close it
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


@contextmanager
def browser_action_proxy(host: str):
    from hearth_nb.egress_policy import egress_eval_mode_enabled
    from hearth_nb.http_egress import egress_http_proxy_port
    port, token = egress_http_proxy_port(), os.urandom(32).hex()
    if not port or egress_eval_mode_enabled():
        raise RuntimeError("Browser action egress unavailable")
    try:
        if not _send({"op": "open_browser_action", "span_id": token, "host": host}):
            raise RuntimeError("Browser action egress refused")
        yield f"http://hearth:{token}@127.0.0.1:{port}"
    finally:
        span_close(token) or span_close(token)


def span_redirect(span_id: str, host: str) -> bool:
    return _send({"op": "redirect", "span_id": span_id, "host": host})


def request_redirect_host(span_id: str | None, host: str) -> bool:
    if not permit_ipc_configured():
        return True
    if not span_id:
        return False
    return span_redirect(span_id, host)
