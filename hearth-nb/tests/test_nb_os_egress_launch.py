"""Hermetic tests for OS egress launcher (permit fd inheritance)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from hearth_nb.egress_proxy import _start_permit_server
from hearth_nb.egress_proxy_client import dup_permit_socket_to_fd


@pytest.fixture
def permit_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sock_path = tmp_path / "permit.sock"
    monkeypatch.setenv("HEARTH_NB_EGRESS_PERMIT_SOCKET", str(sock_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))


def test_dup_permit_fd_is_inherited_by_subprocess(permit_env: None) -> None:
    permit_server = _start_permit_server()
    child = (
        "import socket, sys\n"
        "try:\n"
        "    socket.socket(fileno=3).close()\n"
        "except OSError:\n"
        "    sys.exit(2)\n"
        "sys.exit(0)\n"
    )
    try:
        dup_permit_socket_to_fd(3)
        proc = subprocess.run(
            [sys.executable, "-c", child],
            capture_output=True,
            text=True,
            check=False,
            pass_fds=(3,),
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
    finally:
        permit_server.close()