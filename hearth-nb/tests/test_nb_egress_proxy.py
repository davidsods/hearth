"""Hermetic tests for localhost egress CONNECT proxy (HEA-242)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from time import sleep

import pytest

from hearth_nb.egress_enforce import maybe_install_egress_enforce
from hearth_nb.egress_enforce import uninstall_egress_enforce_for_tests
from hearth_nb.egress_policy import user_egress_tool
from hearth_nb.egress_policy import sbpl_profile_has_wildcard_remote
from hearth_nb.egress_proxy import _parse_connect_target
from hearth_nb.egress_proxy import _start_permit_server
from hearth_nb.egress_proxy import _STOCK_CREATE_CONNECTION
from hearth_nb.egress_proxy import evaluate_connect_for_proxy
from hearth_nb.egress_proxy import proxy_destination_allowed
from hearth_nb.egress_proxy import serve_proxy
from hearth_nb.egress_proxy import _get_registry
from hearth_nb.egress_proxy_client import dup_permit_socket_to_fd
from hearth_nb.egress_proxy_client import mark_inherited_permit_ipc_authenticated_for_tests
from hearth_nb.egress_proxy_client import permit_ipc_handoff_on_fd
from hearth_nb.egress_proxy_client import reset_permit_ipc_client_for_tests
from hearth_nb.egress_proxy_client import span_close
from hearth_nb.egress_proxy_client import span_open_tool
from hearth_nb.egress_proxy_client import span_redirect
from hearth_nb.egress_proxy_handoff import handoff_secret
from hearth_nb.egress_proxy_policy import static_connect_allowlist_hosts
from hearth_nb.egress_proxy_resolve import vetted_upstream_peer
from hearth_nb.egress_proxy_tls import build_tls_client_hello
from hearth_nb.egress_proxy_tls import verify_tunnel_client_identity
from hearth_nb.os_egress import profile_denies_permit_socket_path
from hearth_nb.os_egress import profile_excludes_wildcard_remote_ports
from hearth_nb.os_egress import render_sandbox_profile


@pytest.fixture(autouse=True)
def _restore_stock_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    uninstall_egress_enforce_for_tests()
    _get_registry().clear()
    monkeypatch.setattr(socket, "create_connection", _STOCK_CREATE_CONNECTION)
    yield
    _get_registry().clear()
    uninstall_egress_enforce_for_tests()


@pytest.fixture
def proxy_ipc_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    reset_permit_ipc_client_for_tests()
    sock_path = tmp_path / "permit.sock"
    monkeypatch.setenv("HEARTH_NB_EGRESS_PERMIT_SOCKET", str(sock_path))
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(tmp_path / "egress.jsonl"))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.delenv("HEARTH_NB_EGRESS_PERMIT_FD", raising=False)
    yield sock_path
    reset_permit_ipc_client_for_tests()


# launch-sandbox passes permit IPC on fd 3; in this CI VM fd 3 is reserved, so use a
# high fd for in-process multiplex tests (subprocess launch tests still use fd 3).
_PERMIT_INHERITED_FD = 20


def _start_permit_ipc(monkeypatch: pytest.MonkeyPatch) -> object:
    reset_permit_ipc_client_for_tests()
    server = _start_permit_server()
    token = handoff_secret()
    assert token
    monkeypatch.setenv("HEARTH_NB_EGRESS_PERMIT_HANDOFF_TOKEN", token)
    return server


def test_parse_connect_target_default_port() -> None:
    assert _parse_connect_target("CONNECT example.com HTTP/1.1") == ("example.com", 443)


def test_proxy_denies_non_allowlisted_host() -> None:
    assert proxy_destination_allowed("evil.example", 443) is False


def test_proxy_allows_baseline_host() -> None:
    assert proxy_destination_allowed("api.telegram.org", 443) is True


def test_span_ipc_does_not_authorize_arbitrary_host(
    proxy_ipc_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    permit_server = _start_permit_ipc(monkeypatch)
    try:
        assert span_open_tool("span-a", "research_web_page", ["evil.example"]) is True
        assert evaluate_connect_for_proxy("evil.example", 443).allowed is False
    finally:
        span_close("span-a")
        permit_server.close()


def test_tool_span_primes_declared_host_for_proxy_connect(
    proxy_ipc_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", "1")
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    assert maybe_install_egress_enforce() is True
    permit_server = _start_permit_ipc(monkeypatch)
    try:
        with user_egress_tool("research_web_page", declared_hosts=("first.example",)):
            assert evaluate_connect_for_proxy("first.example", 443).allowed is True
    finally:
        permit_server.close()
        uninstall_egress_enforce_for_tests()


def test_research_dynamic_requires_flag_and_active_span(
    proxy_ipc_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    permit_server = _start_permit_ipc(monkeypatch)
    try:
        monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "0")
        assert span_open_tool("span-b", "research_web_page", ["research.example"]) is True
        assert evaluate_connect_for_proxy("research.example", 443).allowed is False
        monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
        assert evaluate_connect_for_proxy("research.example", 443).allowed is False
        assert span_open_tool("span-c", "research_web_page", ["research.example"]) is True
        assert evaluate_connect_for_proxy("research.example", 443).allowed is False
        assert span_redirect("span-c", "research.example") is True
        assert evaluate_connect_for_proxy("research.example", 443).allowed is True
        assert span_close("span-c") is True
    finally:
        permit_server.close()


def test_unattributed_baseline_connect_logged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_path = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log_path))
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.touch()
    server = serve_proxy(port=0)
    host, port = server.server_address
    assert isinstance(port, int)
    try:
        client = _STOCK_CREATE_CONNECTION((host, port), timeout=3.0)
        try:
            client.sendall(
                b"CONNECT api.telegram.org:443 HTTP/1.1\r\nHost: api.telegram.org\r\n\r\n"
            )
            data = client.recv(256)
            assert b"200" in data.split(b"\r\n", 1)[0]
            client.sendall(build_tls_client_hello("api.telegram.org"))
            sleep(0.3)
        finally:
            client.close()
        log = log_path
        rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        connect_rows = [row for row in rows if row.get("kind") == "egress_connect"]
        assert connect_rows
        assert any(row.get("attribution") == "unattributed" for row in connect_rows)
    finally:
        server.shutdown()
        server.server_close()


def test_static_allowlist_excludes_tavily_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_TAVILY_ENABLED", "0")
    hosts = static_connect_allowlist_hosts()
    assert "api.tavily.com" not in hosts
    assert "duckduckgo.com" in hosts


def test_render_sandbox_profile_remote_ip_rules_include_port() -> None:
    from hearth_nb.os_egress import profile_remote_ip_rules_include_port

    text = render_sandbox_profile(
        allow_remote_hosts=True,
        ollama_port=11434,
        proxy_port=18443,
        permit_socket_path="/tmp/hearth-nb-permit.sock",
    )
    assert profile_remote_ip_rules_include_port(text)


def test_dup_permit_socket_to_fd_does_not_close_target(
    proxy_ipc_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    permit_server = _start_permit_ipc(monkeypatch)
    try:
        dup_permit_socket_to_fd(_PERMIT_INHERITED_FD)
        probe = os.dup(_PERMIT_INHERITED_FD)
        os.close(probe)
        import gc

        gc.collect()
        probe = os.dup(_PERMIT_INHERITED_FD)
        os.close(probe)
    except OSError:
        pytest.fail("inherited permit fd was closed by dup_permit_socket_to_fd")
    finally:
        permit_server.close()


def test_permit_ipc_multiplexes_open_redirect_close(
    proxy_ipc_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    permit_server = _start_permit_ipc(monkeypatch)
    try:
        dup_permit_socket_to_fd(_PERMIT_INHERITED_FD)
        token = handoff_secret()
        assert token
        permit_ipc_handoff_on_fd(_PERMIT_INHERITED_FD, token)
        monkeypatch.setenv("HEARTH_NB_EGRESS_PERMIT_FD", str(_PERMIT_INHERITED_FD))
        monkeypatch.delenv("HEARTH_NB_EGRESS_PERMIT_HANDOFF_TOKEN", raising=False)
        reset_permit_ipc_client_for_tests()
        mark_inherited_permit_ipc_authenticated_for_tests()
        assert span_open_tool("mx-span", "research_web_page", ["mx.example"]) is True
        assert span_redirect("mx-span", "mx.example") is True
        assert span_close("mx-span") is True
        assert evaluate_connect_for_proxy("mx.example", 443).allowed is False
    finally:
        permit_server.close()


def test_render_sandbox_profile_has_no_wildcard_remote_by_default() -> None:
    permit_path = "/tmp/hearth-nb-permit.sock"
    text = render_sandbox_profile(
        allow_remote_hosts=True,
        ollama_port=11434,
        proxy_port=18443,
        permit_socket_path=permit_path,
    )
    assert profile_excludes_wildcard_remote_ports(text)
    assert sbpl_profile_has_wildcard_remote(text) is False
    assert profile_denies_permit_socket_path(text, permit_path)


def test_permit_ipc_rejects_foreign_peer(
    proxy_ipc_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    permit_server = _start_permit_ipc(monkeypatch)
    script = """
import os, sys
from hearth_nb.egress_proxy_client import perform_permit_ipc_handoff, reset_permit_ipc_client_for_tests
import socket
reset_permit_ipc_client_for_tests()
sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
sock.connect(os.environ["HEARTH_NB_EGRESS_PERMIT_SOCKET"])
ok = perform_permit_ipc_handoff(sock, "not-the-launch-token")
sock.close()
sys.exit(0 if ok else 1)
"""
    env = os.environ.copy()
    env["HEARTH_NB_EGRESS_PERMIT_SOCKET"] = str(proxy_ipc_env)
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0
        assert evaluate_connect_for_proxy("evil.example", 443).allowed is False
    finally:
        permit_server.close()


def test_redirect_expires_after_ttl_when_close_fails(
    proxy_ipc_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_EGRESS_PERMIT_SPAN_TTL_SEC", "0.05")
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    permit_server = _start_permit_ipc(monkeypatch)
    try:
        assert span_open_tool("ttl-span", "research_web_page", ["ttl.example"]) is True
        assert span_redirect("ttl-span", "ttl.example") is True
        assert evaluate_connect_for_proxy("ttl.example", 443).allowed is True
        clock[0] += 0.2
        assert evaluate_connect_for_proxy("ttl.example", 443).allowed is False
    finally:
        permit_server.close()


def test_tls_sni_must_match_connect_host() -> None:
    hello = build_tls_client_hello("allowed.example")
    assert verify_tunnel_client_identity(
        hello,
        authorized_host="allowed.example",
        port=443,
    ) == (True, "tls-sni-ok")
    bad = build_tls_client_hello("evil.example")
    ok, reason = verify_tunnel_client_identity(
        bad,
        authorized_host="allowed.example",
        port=443,
    )
    assert ok is False
    assert reason.startswith("sni-mismatch:")


def test_connect_rejects_sni_fronting(
    proxy_ipc_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(proxy_ipc_env.parent / "egress.jsonl"))
    permit_server = _start_permit_ipc(monkeypatch)
    server = serve_proxy(port=0)
    host, port = server.server_address
    assert isinstance(port, int)
    try:
        assert span_open_tool("sni-span", "research_web_page", ["allowed.example"]) is True
        assert span_redirect("sni-span", "allowed.example") is True
        client = _STOCK_CREATE_CONNECTION((host, port), timeout=3.0)
        try:
            client.sendall(
                b"CONNECT allowed.example:443 HTTP/1.1\r\nHost: allowed.example\r\n\r\n"
            )
            resp = client.recv(256)
            assert b"200" in resp.split(b"\r\n", 1)[0]
            client.sendall(build_tls_client_hello("evil.example"))
            client.settimeout(1.0)
            client.settimeout(0.5)
            assert client.recv(64) == b""
        finally:
            client.close()
        assert evaluate_connect_for_proxy("allowed.example", 443).allowed is True
    finally:
        server.shutdown()
        server.server_close()
        permit_server.close()


def test_vetted_upstream_refuses_ip_literal() -> None:
    assert vetted_upstream_peer("93.184.216.34", 443) is None


def test_vetted_upstream_refuses_cgnat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket as socket_mod

    def _fake_getaddrinfo(host: str, port: int, *args: object, **kwargs: object) -> list:
        del host, args, kwargs
        return [(socket_mod.AF_INET, socket_mod.SOCK_STREAM, 6, "", ("100.64.0.5", port))]

    monkeypatch.setattr(socket_mod, "getaddrinfo", _fake_getaddrinfo)
    assert vetted_upstream_peer("carrier.example", 443) is None


def _assert_connect_relay() -> None:
    timeout = 10.0
    hello = build_tls_client_hello("relay.test")
    payload = b"relay-payload-bytes"
    with ExitStack() as stack:
        monkeypatch = stack.enter_context(pytest.MonkeyPatch.context())
        listener = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(timeout)
        upstream_address = listener.getsockname()

        def _fake_vetted(hostname: str, port: int) -> tuple[str, int]:
            assert (hostname, port) == ("relay.test", 443)
            return upstream_address

        monkeypatch.setattr("hearth_nb.egress_proxy.vetted_upstream_peer", _fake_vetted)
        permit_server = _start_permit_ipc(monkeypatch)
        stack.callback(permit_server.close)
        server = stack.enter_context(serve_proxy(port=0))
        stack.callback(server.shutdown)
        assert span_open_tool("relay-span", "research_web_page", ["relay.test"]) is True
        stack.callback(span_close, "relay-span")
        assert span_redirect("relay-span", "relay.test") is True

        with (
            _STOCK_CREATE_CONNECTION(server.server_address, timeout=timeout) as client,
            client.makefile("rb") as response,
        ):
            client.sendall(b"CONNECT relay.test:443 HTTP/1.1\r\nHost: relay.test\r\n\r\n")
            status = response.readline()
            assert status == b"HTTP/1.1 200 Connection Established\r\n", status
            assert response.readline() == b"\r\n", "Incomplete CONNECT response"
            client.sendall(hello)

            upstream, _ = listener.accept()
            with upstream, upstream.makefile("rb") as received:
                upstream.settimeout(timeout)
                assert received.read(len(hello)) == hello, "Upstream did not receive the ClientHello"
                # Wait for prefetch to reach the upstream before exercising the relay loop.
                client.sendall(payload)
                assert received.read(len(payload)) == payload, "Upstream did not receive the relay payload"
                upstream.sendall(b"OK")
                assert response.read(2) == b"OK", "Client did not receive the upstream reply"


def test_connect_relays_bytes(
    proxy_ipc_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The daemon launches the proxy in a separate process. In the full pytest
    # process, open trace databases can push relay sockets past select()'s fd limit.
    monkeypatch.delenv("HEARTH_NB_EGRESS_PERMIT_SPAN_TTL_SEC", raising=False)
    script = """
import logging
import runpy
import sys

logging.basicConfig(level=logging.DEBUG)
runpy.run_path(sys.argv[1])["_assert_connect_relay"]()
"""
    proc = subprocess.run(
        [sys.executable, "-c", script, __file__],
        capture_output=True,
        text=True,
        timeout=45.0,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
