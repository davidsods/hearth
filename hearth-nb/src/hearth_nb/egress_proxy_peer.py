"""Unix-socket peer PID checks for egress permit IPC (HEA-242; stdlib only)."""

from __future__ import annotations

import os
import socket
import struct
import sys
from pathlib import Path

_PEER_PID_ENV = "HEARTH_NB_EGRESS_PERMIT_PEER_PID"
_PEER_PID_FILE = "os-egress-permit-peer.pid"


def expected_permit_peer_pid() -> int | None:
    raw = os.environ.get(_PEER_PID_ENV, "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            return None
    data = os.environ.get("HEARTH_DATA_DIR", "").strip()
    if not data:
        return None
    path = Path(data).expanduser() / _PEER_PID_FILE
    try:
        text = path.read_text(encoding="utf-8").strip()
        return int(text) if text else None
    except (OSError, ValueError):
        return None


def unix_socket_peer_pid(sock: socket.socket) -> int | None:
    """Return peer PID for a connected Unix stream socket, or None if unknown."""
    if sys.platform == "darwin":
        local_peerpid = getattr(socket, "LOCAL_PEERPID", None)
        if local_peerpid is not None:
            try:
                raw = sock.getsockopt(socket.SOL_LOCAL, local_peerpid, 4)
                return int(struct.unpack("i", raw)[0])
            except OSError:
                return None
    elif sys.platform.startswith("linux"):
        so_peer_cred = getattr(socket, "SO_PEERCRED", None)
        if so_peer_cred is None:
            return None
        try:
            raw = sock.getsockopt(socket.SOL_SOCKET, so_peer_cred, struct.calcsize("iii"))
            pid, _uid, _gid = struct.unpack("iii", raw)
            return int(pid)
        except OSError:
            return None
    return None


def permit_ipc_peer_authorized(peer_pid: int | None) -> bool:
    expected = expected_permit_peer_pid()
    if expected is None or expected <= 0:
        return False
    if peer_pid is None:
        return False
    return int(peer_pid) == int(expected)