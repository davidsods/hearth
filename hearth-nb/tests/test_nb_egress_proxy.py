"""Hermetic tests for localhost egress CONNECT proxy (HEA-242)."""

from __future__ import annotations

import json
import os
import socket
import threading
from pathlib import Path

import pytest

from hearth_nb.egress_enforce import uninstall_egress_enforce_for_tests
from hearth_nb.egress_policy import sbpl_profile_has_wildcard_remote
from hearth_nb.egress_proxy import _parse_connect_target
from hearth_nb.egress_proxy import _start_permit_server
from hearth_nb.egress_proxy import _STOCK_CREATE_CONNECTION
from hearth_nb.egress_proxy import effective_allowlist_hosts
from hearth_nb.egress_proxy import proxy_destination_allowed
from hearth_nb.egress_proxy import serve_proxy
from hearth_nb.egress_proxy_client import span_close
from hearth_nb.egress_proxy_client import span_open_tool
from hearth_nb.egress_proxy_policy import granted_hosts_for_tool_open
from hearth_nb.egress_proxy_resolve import vetted_upstream_peer
from hearth_nb.os_egress import profile_excludes_wildcard_remote_ports
from hearth_nb.os_egress import render_sandbox_profile


@pytest.fixture(autouse=True)
def _restore_stock_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    uninstall_egress_enforce_for_tests()
    monkeypatch.setattr(socket, "create_connection", _STOCK_CREATE_CONNECTION)
    yield
    uninstall_egress_enforce_for_tests()


@pytest.fixture
def proxy_ipc_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    sock_path = tmp_path / "permit.sock"
    monkeypatch.setenv("HEARTH_NB_EGRESS_PROXY_TOKEN", "test-token")
    monkeypatch.setenv("HEARTH_NB_EGRESS_PERMIT_SOCKET", str(sock_path))
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(tmp_path / "egress.jsonl"))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    return sock_path


def test_parse_connect_target_default_port() -> None:
    assert _parse_connect_target("CONNECT example.com HTTP/1.1") == ("example.com", 443)


def test_proxy_denies_non_allowlisted_host() -> None:
    assert proxy_destination_allowed("evil.example", 443) is False


def test_proxy_allows_baseline_host() -> None:
    assert proxy_destination_allowed("api.telegram.org", 443) is True


def test_policy_rejects_search_web_extra_hosts() -> None:
    granted = granted_hosts_for_tool_open("search_web", ["evil.example"])
    assert granted is not None
    assert "evil.example" not in granted
    assert "api.telegram.org" in granted or "duckduckgo.com" in granted


def test_ipc_rejects_out_of_policy_tool_hosts(proxy_ipc_env: Path) -> None:
    permit_server = _start_permit_server()
    try:
        assert span_open_tool("span-a", "search_web", ["evil.example"]) is True
        assert "evil.example" not in effective_allowlist_hosts()
    finally:
        permit_server.close()


def test_ipc_dynamic_research_host(proxy_ipc_env: Path) -> None:
    permit_server = _start_permit_server()
    try:
        assert span_open_tool("span-b", "research_web_page", ["research.example"]) is True
        assert proxy_destination_allowed("research.example", 443) is True
        assert span_close("span-b") is True
        assert not proxy_destination_allowed("research.example", 443)
    finally:
        permit_server.close()


def test_render_sandbox_profile_has_no_wildcard_remote_by_default() -> None:
    text = render_sandbox_profile(
        allow_remote_hosts=True,
        ollama_port=11434,
        proxy_port=18443,
        permit_socket_path="/tmp/hearth-nb-permit.sock",
    )
    assert profile_excludes_wildcard_remote_ports(text)
    assert sbpl_profile_has_wildcard_remote(text) is False
    assert "/tmp/hearth-nb-permit.sock" in text


def test_vetted_upstream_refuses_ip_literal() -> None:
    assert vetted_upstream_peer("93.184.216.34", 443) is None


def _connect_expect(host: str, port: int, request_host: str, *, expect_ok: bool) -> bytes:
    client = _STOCK_CREATE_CONNECTION((host, port), timeout=3.0)
    try:
        client.sendall(
            f"CONNECT {request_host}:443 HTTP/1.1\r\nHost: {request_host}\r\n\r\n".encode()
        )
        data = client.recv(4096)
        status = data.split(b"\r\n", 1)[0]
        if expect_ok:
            assert b"200" in status
        else:
            assert b"403" in status or b"502" in status
        return data
    finally:
        client.close()


def test_proxy_server_denies_and_allows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(tmp_path / "egress.jsonl"))
    server = serve_proxy(port=0)
    host, port = server.server_address
    assert isinstance(port, int)
    try:
        _connect_expect(host, port, "evil.example", expect_ok=False)
        log = tmp_path / "egress.jsonl"
        rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        assert any(row.get("kind") == "egress_blocked" and row.get("layer") == "proxy" for row in rows)
    finally:
        server.shutdown()
        server.server_close()


def test_connect_relays_bytes(
    proxy_ipc_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received = threading.Event()
    payload = b"relay-payload-bytes"

    def _echo_server() -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port_holder.append(sock.getsockname()[1])
        conn, _addr = sock.accept()
        data = conn.recv(len(payload))
        if data == payload:
            received.set()
        conn.sendall(b"OK")
        conn.close()
        sock.close()

    port_holder: list[int] = []
    threading.Thread(target=_echo_server, daemon=True).start()
    for _ in range(50):
        if port_holder:
            break
        threading.Event().wait(0.01)
    assert port_holder

    echo_port = port_holder[0]

    def _fake_vetted(hostname: str, port: int) -> tuple[str, int] | None:
        if hostname == "relay.test":
            return "127.0.0.1", echo_port
        return vetted_upstream_peer(hostname, port)

    monkeypatch.setattr("hearth_nb.egress_proxy.vetted_upstream_peer", _fake_vetted)

    permit_server = _start_permit_server()
    server = serve_proxy(port=0)
    proxy_host, proxy_port = server.server_address
    assert isinstance(proxy_port, int)
    try:
        assert span_open_tool("relay-span", "research_web_page", ["relay.test"]) is True
        client = _STOCK_CREATE_CONNECTION((proxy_host, proxy_port), timeout=3.0)
        try:
            client.sendall(
                b"CONNECT relay.test:443 HTTP/1.1\r\nHost: relay.test\r\n\r\n"
            )
            header = client.recv(256)
            assert b"200" in header.split(b"\r\n", 1)[0]
            client.sendall(payload)
            client.recv(16)
        finally:
            client.close()
        assert received.wait(timeout=3.0)
    finally:
        server.shutdown()
        server.server_close()
        permit_server.close()