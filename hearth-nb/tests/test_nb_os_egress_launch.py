"""Hermetic tests for OS egress launcher (permit fd inheritance)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from hearth_nb.egress_proxy import _start_permit_server
from hearth_nb.egress_proxy_client import dup_permit_socket_to_fd
from hearth_nb.egress_proxy_client import mark_inherited_permit_ipc_authenticated_for_tests
from hearth_nb.egress_proxy_client import permit_ipc_handoff_on_fd
from hearth_nb.egress_proxy_client import reset_permit_ipc_client_for_tests
from hearth_nb.egress_proxy_client import span_close
from hearth_nb.egress_proxy_client import span_open_tool
from hearth_nb.egress_proxy_handoff import handoff_secret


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


def test_handoff_then_multiplex_ipc_on_fd3(permit_env: None) -> None:
    permit_server = _start_permit_server()
    token = handoff_secret()
    assert token
    child = f"""
import os
from hearth_nb.egress_proxy_client import (
    mark_inherited_permit_ipc_authenticated_for_tests,
    permit_ipc_handoff_on_fd,
    reset_permit_ipc_client_for_tests,
    span_close,
    span_open_tool,
)
token = {token!r}
permit_ipc_handoff_on_fd(3, token)
os.environ["HEARTH_NB_EGRESS_PERMIT_FD"] = "3"
reset_permit_ipc_client_for_tests()
mark_inherited_permit_ipc_authenticated_for_tests()
assert span_open_tool("launch-span", "research_web_page", ["launch.example"])
assert span_close("launch-span")
"""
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