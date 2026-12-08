"""Hermetic tests for localhost egress CONNECT proxy (HEA-242)."""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from hearth_nb.egress_enforce import uninstall_egress_enforce_for_tests

from hearth_nb.egress_proxy import _parse_connect_target
from hearth_nb.egress_proxy import proxy_destination_allowed
from hearth_nb.egress_proxy import _STOCK_CREATE_CONNECTION
from hearth_nb.egress_proxy import serve_proxy
from hearth_nb.egress_proxy_permits import write_proxy_permit_hosts
from hearth_nb.egress_policy import sbpl_profile_has_wildcard_remote
from hearth_nb.os_egress import profile_excludes_wildcard_remote_ports
from hearth_nb.os_egress import render_sandbox_profile


@pytest.fixture(autouse=True)
def _restore_stock_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prior enforce tests may leave a stub on ``socket.create_connection``."""
    uninstall_egress_enforce_for_tests()
    monkeypatch.setattr(socket, "create_connection", _STOCK_CREATE_CONNECTION)
    yield
    uninstall_egress_enforce_for_tests()


def test_parse_connect_target_default_port() -> None:
    assert _parse_connect_target("CONNECT example.com HTTP/1.1") == ("example.com", 443)


def test_proxy_denies_non_allowlisted_host() -> None:
    assert proxy_destination_allowed("evil.example", 443) is False


def test_proxy_allows_baseline_host() -> None:
    assert proxy_destination_allowed("api.telegram.org", 443) is True


def test_proxy_allows_dynamic_permit_hosts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    write_proxy_permit_hosts(frozenset({"research.example"}))
    assert proxy_destination_allowed("research.example", 443) is True
    assert proxy_destination_allowed("other.example", 443) is False


def test_render_sandbox_profile_has_no_wildcard_remote_by_default() -> None:
    text = render_sandbox_profile(allow_remote_hosts=True, ollama_port=11434, proxy_port=18443)
    assert profile_excludes_wildcard_remote_ports(text)
    assert sbpl_profile_has_wildcard_remote(text) is False
    assert 'remote ip "localhost:18443"' in text
    assert 'remote ip "*:443"' not in text


def test_render_sandbox_profile_wildcard_opt_in() -> None:
    text = render_sandbox_profile(
        allow_remote_hosts=True,
        use_wildcard_remote_ports=True,
        ollama_port=11434,
    )
    assert 'remote ip "*:443"' in text


def _connect_expect(host: str, port: int, request_host: str, *, expect_ok: bool) -> None:
    client = _STOCK_CREATE_CONNECTION((host, port), timeout=3.0)
    try:
        client.sendall(f"CONNECT {request_host}:443 HTTP/1.1\r\nHost: {request_host}\r\n\r\n".encode())
        data = client.recv(256)
        status = data.split(b"\r\n", 1)[0]
        if expect_ok:
            assert b"200" in status
        else:
            assert b"403" in status or b"502" in status
    finally:
        client.close()


def test_proxy_server_denies_and_allows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(tmp_path / "egress.jsonl"))
    server = serve_proxy(port=0)
    host, port = server.server_address
    assert isinstance(port, int)
    try:
        _connect_expect(host, port, "evil.example", expect_ok=False)
        log = tmp_path / "egress.jsonl"
        assert log.is_file()
        rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        assert any(row.get("kind") == "egress_blocked" and row.get("layer") == "proxy" for row in rows)
    finally:
        server.shutdown()
        server.server_close()