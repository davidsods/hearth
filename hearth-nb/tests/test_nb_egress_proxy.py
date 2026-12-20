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


# HEA-352: the relay and browser upstream connect must not use select.select(), which
# fails with "filedescriptor out of range in select()" once FDs exceed 1024.
import select
import selectors
import threading

from hearth_nb import egress_proxy as _egress_proxy_mod
from hearth_nb.egress_proxy import _relay_sockets


def _raise_select_fd_limit(*_args: object, **_kwargs: object) -> None:
    raise ValueError("filedescriptor out of range in select()")


def _closed(sock: socket.socket) -> bool:
    return sock.fileno() == -1


def _run_relay(left: socket.socket, right: socket.socket, prefetch: bytes = b"") -> threading.Thread:
    thread = threading.Thread(target=_relay_sockets, args=(left, right), kwargs={"left_prefetch": prefetch}, daemon=True)
    thread.start()
    return thread


def test_relay_sockets_uses_selectors_and_relays_both_directions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(select, "select", _raise_select_fd_limit)
    assert not hasattr(_egress_proxy_mod, "select")
    client_end, left = socket.socketpair()
    right, upstream_end = socket.socketpair()
    with client_end, upstream_end:
        client_end.settimeout(5.0)
        upstream_end.settimeout(5.0)
        thread = _run_relay(left, right, prefetch=b"PRE")
        assert upstream_end.recv(3) == b"PRE"
        client_end.sendall(b"hello upstream")
        assert upstream_end.recv(64) == b"hello upstream"
        upstream_end.sendall(b"hello client")
        assert client_end.recv(64) == b"hello client"
        # EOF from the client closes the tunnel on both sides.
        client_end.shutdown(socket.SHUT_WR)
        assert upstream_end.recv(64) == b""
        thread.join(5.0)
        assert not thread.is_alive()
        assert _closed(left) and _closed(right)


def test_relay_sockets_closes_both_sides_on_idle_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(select, "select", _raise_select_fd_limit)
    assert _egress_proxy_mod._RELAY_IDLE_TIMEOUT == 60.0
    monkeypatch.setattr(_egress_proxy_mod, "_RELAY_IDLE_TIMEOUT", 0.3)
    client_end, left = socket.socketpair()
    right, upstream_end = socket.socketpair()
    with client_end, upstream_end:
        upstream_end.settimeout(5.0)
        started = time.monotonic()
        thread = _run_relay(left, right)
        thread.join(5.0)
        assert not thread.is_alive()
        assert time.monotonic() - started >= 0.3
        assert upstream_end.recv(16) == b""
        assert _closed(left) and _closed(right)


def test_relay_sockets_closes_selector_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(select, "select", _raise_select_fd_limit)
    created: list[selectors.BaseSelector] = []
    real_selector = selectors.DefaultSelector

    def _tracking_selector() -> selectors.BaseSelector:
        sel = real_selector()
        created.append(sel)
        return sel

    monkeypatch.setattr(selectors, "DefaultSelector", _tracking_selector)

    def _closed_left_ready(
        sel: selectors.BaseSelector,
        pair: list[socket.socket],
        timeout: float,
    ) -> list[socket.socket]:
        del pair
        del sel, timeout
        left.close()  # registered socket closed underneath the relay: recv raises OSError.
        return [left]

    monkeypatch.setattr(_egress_proxy_mod, "_relay_ready", _closed_left_ready)
    client_end, left = socket.socketpair()
    right, upstream_end = socket.socketpair()
    with client_end, upstream_end, pytest.raises(OSError):
        _relay_sockets(left, right)
    assert _closed(left) and _closed(right)
    assert len(created) == 1 and created[0].get_map() is None


def test_relay_selector_closed_after_normal_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[selectors.BaseSelector] = []
    real_selector = selectors.DefaultSelector

    def _tracking_selector() -> selectors.BaseSelector:
        sel = real_selector()
        created.append(sel)
        return sel

    monkeypatch.setattr(selectors, "DefaultSelector", _tracking_selector)
    client_end, left = socket.socketpair()
    right, upstream_end = socket.socketpair()
    with client_end, upstream_end:
        thread = _run_relay(left, right)
        client_end.close()
        thread.join(5.0)
        assert not thread.is_alive()
    assert len(created) == 1 and created[0].get_map() is None


def test_relay_sockets_works_above_select_fd_limit() -> None:
    import fcntl

    ballast: list[socket.socket] = []
    dups: list[socket.socket] = []

    def _high_fd_socketpair() -> tuple[socket.socket, socket.socket]:
        a, b = socket.socketpair()
        ballast.extend((a, b))
        try:
            pair = tuple(socket.socket(fileno=fcntl.fcntl(x.fileno(), fcntl.F_DUPFD, 1100)) for x in (a, b))
        except OSError:
            pytest.skip("cannot allocate FDs above 1024 under this process FD limit")
        dups.extend(pair)
        return pair  # type: ignore[return-value]

    try:
        client_end, left = _high_fd_socketpair()
        right, upstream_end = _high_fd_socketpair()
        assert min(left.fileno(), right.fileno()) > 1024
        with pytest.raises(ValueError):
            select.select([left], [], [], 0)
        with client_end, upstream_end:
            client_end.settimeout(5.0)
            upstream_end.settimeout(5.0)
            thread = _run_relay(left, right)
            client_end.sendall(b"ping")
            assert upstream_end.recv(16) == b"ping"
            upstream_end.sendall(b"pong")
            assert client_end.recv(16) == b"pong"
            # Close both descriptors of the upstream end so the relay sees EOF.
            upstream_end.close()
            ballast[-1].close()
            assert client_end.recv(16) == b""
            thread.join(5.0)
            assert not thread.is_alive()
    finally:
        for sock in dups + ballast:
            sock.close()


def test_selector_ready_replaces_select_for_upstream_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(select, "select", _raise_select_fd_limit)
    a, b = socket.socketpair()
    with a, b:
        assert _egress_proxy_mod._selector_ready(a, selectors.EVENT_WRITE, 1.0) is True
        a.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        a.setblocking(False)
        try:
            while True:
                a.send(b"x" * 65536)
        except (BlockingIOError, OSError):
            pass
        started = time.monotonic()
        assert _egress_proxy_mod._selector_ready(a, selectors.EVENT_READ, 0.2) is False
        assert time.monotonic() - started >= 0.2


def test_selector_ready_returns_promptly_when_socket_closed_by_another_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(select, "select", _raise_select_fd_limit)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    remote = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    remote.setblocking(False)
    remote.connect_ex(listener.getsockname())
    peer, _ = listener.accept()
    results: list[tuple[bool, float]] = []

    def _wait() -> None:
        started = time.monotonic()
        # Not writable until the peer reads; here the grant is revoked (socket closed) instead.
        results.append((_egress_proxy_mod._selector_ready(remote, selectors.EVENT_READ, 5.0), time.monotonic() - started))

    with listener, peer:
        thread = threading.Thread(target=_wait, daemon=True)
        thread.start()
        time.sleep(0.2)
        remote.shutdown(socket.SHUT_RDWR)
        remote.close()  # as PermitRegistry._revoke does
        thread.join(5.0)
        assert not thread.is_alive()
    assert results and results[0][0] is False
    assert results[0][1] < 2.0


def _tcp_pair() -> tuple[socket.socket, socket.socket, socket.socket]:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    client = socket.create_connection(listener.getsockname())
    server, _ = listener.accept()
    return listener, server, client


def test_relay_closes_tunnel_on_tcp_urgent_data_like_select(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(select, "select", _raise_select_fd_limit)
    l1, left, client_end = _tcp_pair()
    l2, right, upstream_end = _tcp_pair()
    with l1, l2, client_end, upstream_end:
        client_end.settimeout(5.0)
        upstream_end.settimeout(5.0)
        thread = _run_relay(left, right)
        client_end.sendall(b"before")
        assert upstream_end.recv(16) == b"before"
        upstream_end.sendall(b"U", socket.MSG_OOB)
        thread.join(5.0)
        assert not thread.is_alive()
        assert client_end.recv(16) == b""
        assert _closed(left) and _closed(right)


def test_relay_processes_client_side_before_upstream_when_both_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    # origin/main iterated select()'s readable list, which is ordered like the input pair [left, right].
    monkeypatch.setattr(select, "select", _raise_select_fd_limit)
    client_end, left = socket.socketpair()
    right, upstream_end = socket.socketpair()
    with client_end, upstream_end:
        client_end.settimeout(5.0)
        upstream_end.settimeout(5.0)
        upstream_end.sendall(b"from-upstream")
        client_end.sendall(b"from-client")
        time.sleep(0.1)
        ready = _egress_proxy_mod._relay_ready
        seen: list[list[int]] = []

        def _record(sel: selectors.BaseSelector, pair: list[socket.socket], timeout: float) -> list[socket.socket] | None:
            result = ready(sel, pair, timeout)
            if isinstance(result, list):
                seen.append([pair.index(sock) for sock in result])
            return result

        monkeypatch.setattr(_egress_proxy_mod, "_relay_ready", _record)
        thread = _run_relay(left, right)
        assert upstream_end.recv(16) == b"from-client"
        assert client_end.recv(16) == b"from-upstream"
        client_end.close()
        thread.join(5.0)
        assert seen and seen[0] == [0, 1]


# HEA-378: direct _upstream_connect tests, including a refused upstream (SO_ERROR=ECONNREFUSED),
# and pre-closed socket registration treated as interrupted.
import errno
from typing import Any

_HEA378_HOST = "approved.example"
_HEA378_TOKEN = "b" * 64


def _hea378_browser_grant(monkeypatch: pytest.MonkeyPatch) -> Any:
    registry = _egress_proxy_mod.PermitRegistry()
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    monkeypatch.delenv("HEARTH_EGRESS_EVAL_MODE", raising=False)
    monkeypatch.delenv("HEARTH_NB_EGRESS_PERMIT_SPAN_TTL_SEC", raising=False)
    monkeypatch.setattr(_egress_proxy_mod, "_registry", registry)
    assert registry.open_browser_action(_HEA378_TOKEN, _HEA378_HOST)
    return registry


def _hea378_track_sockets(monkeypatch: pytest.MonkeyPatch) -> list[socket.socket]:
    created: list[socket.socket] = []
    real_socket = socket.socket

    class _TrackingSocket(real_socket):  # type: ignore[misc,valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(socket, "socket", _TrackingSocket)
    return created


def _hea378_spy_so_error(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    seen: list[int] = []
    real_getsockopt = socket.socket.getsockopt

    def _spy(self: socket.socket, level: int, optname: int, *args: Any) -> Any:
        value = real_getsockopt(self, level, optname, *args)
        if (level, optname) == (socket.SOL_SOCKET, socket.SO_ERROR):
            seen.append(value)
        return value

    monkeypatch.setattr(socket.socket, "getsockopt", _spy)
    return seen


def test_upstream_connect_with_browser_token_connects_to_vetted_peer(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = _hea378_browser_grant(monkeypatch)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(5.0)  # fail promptly if _upstream_connect never dials this listener
    port = listener.getsockname()[1]
    monkeypatch.setattr(_egress_proxy_mod, "vetted_upstream_peer", lambda hostname, p: ("127.0.0.1", port))
    so_errors = _hea378_spy_so_error(monkeypatch)
    with listener:
        remote = _egress_proxy_mod._upstream_connect(_HEA378_HOST, 443, _HEA378_TOKEN)
        with remote:
            assert remote.gettimeout() == 15
            assert remote in registry._actions[_HEA378_TOKEN][1]
            upstream, _ = listener.accept()
            with upstream:
                remote.settimeout(5.0)
                upstream.settimeout(5.0)
                remote.sendall(b"ping")
                assert upstream.recv(16) == b"ping"
    assert so_errors == [0]


def test_upstream_connect_with_browser_token_refuses_so_error_econnrefused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Deterministic refused upstream: the dial stays pending (EINPROGRESS), the socket becomes
    # writable, and SO_ERROR reports ECONNREFUSED.
    _hea378_browser_grant(monkeypatch)
    peer = ("192.0.2.1", 443)  # TEST-NET-1; never dialed because connect is stubbed
    monkeypatch.setattr(_egress_proxy_mod, "vetted_upstream_peer", lambda hostname, p: peer)
    connects: list[object] = []

    def _pending_connect(self: socket.socket, address: object) -> None:
        connects.append(address)
        raise BlockingIOError(errno.EINPROGRESS, "operation now in progress")

    monkeypatch.setattr(socket.socket, "connect", _pending_connect)
    waits: list[tuple[int, float]] = []

    def _write_ready(sock: socket.socket, events: int, timeout: float) -> bool:
        waits.append((events, timeout))
        return True

    monkeypatch.setattr(_egress_proxy_mod, "_selector_ready", _write_ready)
    so_errors: list[int] = []
    real_getsockopt = socket.socket.getsockopt

    def _refused_getsockopt(self: socket.socket, level: int, optname: int, *args: Any) -> Any:
        if (level, optname) == (socket.SOL_SOCKET, socket.SO_ERROR):
            so_errors.append(errno.ECONNREFUSED)
            return errno.ECONNREFUSED
        return real_getsockopt(self, level, optname, *args)

    monkeypatch.setattr(socket.socket, "getsockopt", _refused_getsockopt)
    created = _hea378_track_sockets(monkeypatch)
    with pytest.raises(OSError, match="browser upstream unavailable"):
        _egress_proxy_mod._upstream_connect(_HEA378_HOST, 443, _HEA378_TOKEN)
    assert connects == [peer]
    assert waits == [(selectors.EVENT_WRITE, 15.0)]
    assert so_errors == [errno.ECONNREFUSED]
    assert created and all(_closed(sock) for sock in created)


def test_upstream_connect_refuses_when_browser_grant_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    monkeypatch.delenv("HEARTH_NB_EGRESS_PERMIT_SPAN_TTL_SEC", raising=False)
    registry = _egress_proxy_mod.PermitRegistry()  # browser actions enabled, but no grant for the token
    monkeypatch.setattr(_egress_proxy_mod, "_registry", registry)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(0.5)
    port = listener.getsockname()[1]
    monkeypatch.setattr(_egress_proxy_mod, "vetted_upstream_peer", lambda hostname, p: ("127.0.0.1", port))
    connects: list[object] = []
    real_connect = socket.socket.connect

    def _record_connect(self: socket.socket, address: object) -> object:
        connects.append(address)
        return real_connect(self, address)  # type: ignore[arg-type]

    monkeypatch.setattr(socket.socket, "connect", _record_connect)
    created = _hea378_track_sockets(monkeypatch)
    with listener:
        with pytest.raises(OSError, match="browser upstream unavailable"):
            _egress_proxy_mod._upstream_connect(_HEA378_HOST, 443, _HEA378_TOKEN)
        with pytest.raises(TimeoutError):
            listener.accept()  # the listener is reachable, so no dial means the grant check refused
    assert connects == []
    assert created and all(_closed(sock) for sock in created)


def test_upstream_connect_refuses_unvetted_peer(monkeypatch: pytest.MonkeyPatch) -> None:
    _hea378_browser_grant(monkeypatch)
    monkeypatch.setattr(_egress_proxy_mod, "vetted_upstream_peer", lambda hostname, p: None)
    created = _hea378_track_sockets(monkeypatch)
    with pytest.raises(OSError, match="no vetted address"):
        _egress_proxy_mod._upstream_connect(_HEA378_HOST, 443, _HEA378_TOKEN)
    assert created == []


def test_selector_ready_treats_pre_closed_socket_as_interrupted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(select, "select", _raise_select_fd_limit)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.close()
    started = time.monotonic()
    assert _egress_proxy_mod._selector_ready(sock, selectors.EVENT_WRITE, 5.0) is False
    assert time.monotonic() - started < 2.0


def test_relay_sockets_treats_pre_closed_socket_as_interrupted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(select, "select", _raise_select_fd_limit)
    client_end, left = socket.socketpair()
    right, upstream_end = socket.socketpair()
    with client_end, upstream_end:
        left.close()  # closed before the relay registers it
        started = time.monotonic()
        _relay_sockets(left, right)
        assert time.monotonic() - started < 2.0
        assert _closed(left) and _closed(right)
