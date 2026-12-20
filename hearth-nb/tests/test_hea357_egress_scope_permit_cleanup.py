"""HEA-357: close a partially opened proxy permit when scope registration fails (hermetic)."""

from __future__ import annotations

from pathlib import Path

import pytest

import hearth_nb.egress_enforce as enforce
from hearth_nb import egress_proxy_client

_TOOL = "research_web_page"


class _FakeProxy:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.open_ok = True
        self.redirect_results: dict[str, object] = {}
        self.close_result: object = True

    def span_open_tool(self, span_id, tool, hosts):
        self.calls.append(("open_tool", span_id, tool))
        return self.open_ok

    def span_open_channel(self, span_id, channel, hosts):
        self.calls.append(("open_channel", span_id, channel))
        return self.open_ok

    def span_redirect(self, span_id, host):
        self.calls.append(("redirect", span_id, host))
        result = self.redirect_results.get(host, True)
        if isinstance(result, BaseException):
            raise result
        return result

    def span_close(self, span_id):
        self.calls.append(("close", span_id))
        if isinstance(self.close_result, BaseException):
            raise self.close_result
        return self.close_result

    def ops(self) -> list[tuple[str, ...]]:
        return [(call[0], *call[2:]) for call in self.calls]

    def span_ids(self) -> set[str]:
        return {call[1] for call in self.calls}


@pytest.fixture
def proxy(monkeypatch: pytest.MonkeyPatch) -> _FakeProxy:
    fake = _FakeProxy()
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    monkeypatch.setattr(enforce, "egress_enforce_enabled", lambda: True)
    monkeypatch.setattr(enforce, "_proxy_ipc_enabled", lambda: True)
    monkeypatch.setattr(enforce, "_pin_hosts", lambda hosts: frozenset())
    for name in ("span_open_tool", "span_open_channel", "span_redirect", "span_close"):
        monkeypatch.setattr(egress_proxy_client, name, getattr(fake, name))
    return fake


def _assert_context_reset() -> None:
    assert enforce._ACTIVE_TOOL.get() is None
    assert enforce._ACTIVE_CHANNEL.get() is None
    assert enforce.active_proxy_span_id() is None


def test_redirect_registration_timeout_closes_permit(proxy: _FakeProxy) -> None:
    proxy.redirect_results["a.example"] = False  # span_redirect returns False on IPC timeout
    body_ran = False
    with pytest.raises(RuntimeError, match="egress proxy refused redirect host"):
        with enforce.tool_enforce_context(_TOOL, declared_hosts=("a.example",)):
            body_ran = True
    assert not body_ran
    assert proxy.ops() == [("open_tool", _TOOL), ("redirect", "a.example"), ("close",)]
    assert len(proxy.span_ids()) == 1
    _assert_context_reset()


def test_redirect_registration_raising_timeout_closes_permit_and_propagates(proxy: _FakeProxy) -> None:
    original = TimeoutError("permit IPC timed out")
    proxy.redirect_results["a.example"] = original
    with pytest.raises(TimeoutError) as info:
        with enforce.tool_enforce_context(_TOOL, declared_hosts=("a.example",)):
            pass
    assert info.value is original
    assert proxy.ops()[-1] == ("close",)
    _assert_context_reset()


def test_redirect_registration_interrupt_still_closes_permit(proxy: _FakeProxy) -> None:
    proxy.redirect_results["a.example"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        with enforce.tool_enforce_context(_TOOL, declared_hosts=("a.example",)):
            pass
    assert proxy.ops()[-1] == ("close",)
    _assert_context_reset()


def test_second_of_several_redirect_hosts_failing_closes_permit(proxy: _FakeProxy) -> None:
    proxy.redirect_results["b.example"] = False
    with pytest.raises(RuntimeError, match="egress proxy refused redirect host"):
        with enforce.tool_enforce_context(
            _TOOL, declared_hosts=("a.example", "b.example", "c.example")
        ):
            pass
    assert proxy.ops() == [
        ("open_tool", _TOOL),
        ("redirect", "a.example"),
        ("redirect", "b.example"),
        ("close",),
    ]
    _assert_context_reset()


def test_open_timeout_still_attempts_close(proxy: _FakeProxy) -> None:
    proxy.open_ok = False  # a timed-out open may still have been applied by the proxy
    proxy.close_result = False
    with pytest.raises(RuntimeError, match="refused tool span permit request"):
        with enforce.tool_enforce_context(_TOOL, declared_hosts=("a.example",)):
            pass
    assert proxy.ops() == [("open_tool", _TOOL), ("close",), ("close",)]
    assert len(proxy.span_ids()) == 1
    _assert_context_reset()


def test_close_raising_during_unwind_does_not_mask_original(proxy: _FakeProxy) -> None:
    proxy.redirect_results["a.example"] = False
    proxy.close_result = OSError("close timed out")
    with pytest.raises(RuntimeError, match="egress proxy refused redirect host") as info:
        with enforce.tool_enforce_context(_TOOL, declared_hosts=("a.example",)):
            pass
    assert "close timed out" not in str(info.value)
    assert proxy.ops()[-1] == ("close",)
    _assert_context_reset()


def test_close_timing_out_twice_does_not_mask_original(proxy: _FakeProxy) -> None:
    proxy.redirect_results["a.example"] = False
    proxy.close_result = False
    with pytest.raises(RuntimeError, match="egress proxy refused redirect host"):
        with enforce.tool_enforce_context(_TOOL, declared_hosts=("a.example",)):
            pass
    assert proxy.ops()[-2:] == [("close",), ("close",)]
    _assert_context_reset()


def test_body_error_preserved_when_close_raises(proxy: _FakeProxy) -> None:
    proxy.close_result = OSError("close failed")
    with pytest.raises(ValueError, match="tool body failed"):
        with enforce.tool_enforce_context(_TOOL, declared_hosts=("a.example",)):
            raise ValueError("tool body failed")
    _assert_context_reset()


def test_happy_path_opens_registers_and_closes_once(proxy: _FakeProxy) -> None:
    with enforce.tool_enforce_context(_TOOL, declared_hosts=("a.example", "b.example")):
        assert enforce.active_proxy_span_id() in proxy.span_ids()
        assert proxy.ops() == [
            ("open_tool", _TOOL),
            ("redirect", "a.example"),
            ("redirect", "b.example"),
        ]
    assert proxy.ops()[-1] == ("close",)
    assert proxy.ops().count(("close",)) == 1
    assert len(proxy.span_ids()) == 1
    _assert_context_reset()


def test_local_only_tool_never_requests_or_closes_permit(proxy: _FakeProxy) -> None:
    with enforce.tool_enforce_context(_TOOL, declared_hosts=("a.example",), local_only=True):
        pass
    assert proxy.calls == []
    _assert_context_reset()


def test_channel_open_failure_attempts_close(proxy: _FakeProxy) -> None:
    proxy.open_ok = False
    proxy.close_result = False
    with pytest.raises(RuntimeError, match="refused channel span permit request"):
        with enforce.channel_enforce_context("telegram", declared_hosts=("api.telegram.org",)):
            pass
    assert proxy.ops()[0] == ("open_channel", "telegram")
    assert proxy.ops()[1:] == [("close",), ("close",)]
    _assert_context_reset()


def test_channel_happy_path_closes_once(proxy: _FakeProxy) -> None:
    with enforce.channel_enforce_context("telegram", declared_hosts=("api.telegram.org",)):
        pass
    assert proxy.ops() == [("open_channel", "telegram"), ("close",)]
    _assert_context_reset()


def test_real_permit_server_drops_span_after_redirect_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hearth_nb.egress_proxy import _get_registry
    from hearth_nb.egress_proxy import _start_permit_server
    from hearth_nb.egress_proxy_client import reset_permit_ipc_client_for_tests
    from hearth_nb.egress_proxy_handoff import handoff_secret

    monkeypatch.setenv("HEARTH_NB_EGRESS_PERMIT_SOCKET", str(tmp_path / "permit.sock"))
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(tmp_path / "egress.jsonl"))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    monkeypatch.delenv("HEARTH_NB_EGRESS_PERMIT_FD", raising=False)
    monkeypatch.setattr(enforce, "egress_enforce_enabled", lambda: True)
    monkeypatch.setattr(enforce, "_pin_hosts", lambda hosts: frozenset())
    monkeypatch.setattr(egress_proxy_client, "span_redirect", lambda span_id, host: False)
    registry = _get_registry()
    registry.clear()
    reset_permit_ipc_client_for_tests()
    server = _start_permit_server()
    token = handoff_secret()
    assert token
    monkeypatch.setenv("HEARTH_NB_EGRESS_PERMIT_HANDOFF_TOKEN", token)
    seen_open: list[bool] = []
    real_open = egress_proxy_client.span_open_tool

    def _open(span_id, tool, hosts):
        ok = real_open(span_id, tool, hosts)
        seen_open.append(ok and registry.has_active_span())
        return ok

    monkeypatch.setattr(egress_proxy_client, "span_open_tool", _open)
    try:
        with pytest.raises(RuntimeError, match="egress proxy refused redirect host"):
            with enforce.tool_enforce_context(_TOOL, declared_hosts=("a.example",)):
                pass
        assert seen_open == [True]
        assert registry.has_active_span() is False
    finally:
        server.close()
        registry.clear()
        reset_permit_ipc_client_for_tests()
    _assert_context_reset()


def _start_real_permit_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from hearth_nb.egress_proxy import _get_registry
    from hearth_nb.egress_proxy import _start_permit_server
    from hearth_nb.egress_proxy_client import reset_permit_ipc_client_for_tests
    from hearth_nb.egress_proxy_handoff import handoff_secret

    monkeypatch.setenv("HEARTH_NB_EGRESS_PERMIT_SOCKET", str(tmp_path / "permit.sock"))
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(tmp_path / "egress.jsonl"))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    monkeypatch.delenv("HEARTH_NB_EGRESS_PERMIT_FD", raising=False)
    _get_registry().clear()
    reset_permit_ipc_client_for_tests()
    server = _start_permit_server()
    token = handoff_secret()
    assert token
    monkeypatch.setenv("HEARTH_NB_EGRESS_PERMIT_HANDOFF_TOKEN", token)
    return server, token, _get_registry()


def _stop_real_permit_server(server) -> None:
    from hearth_nb.egress_proxy import _get_registry
    from hearth_nb.egress_proxy_client import reset_permit_ipc_client_for_tests

    reset_permit_ipc_client_for_tests()
    server.close()
    _get_registry().clear()


def test_ipc_reply_skips_stale_reply_from_timed_out_request() -> None:
    import socket

    from hearth_nb.egress_proxy_client import send_permit_ipc_line

    client, peer = socket.socketpair()
    try:
        peer.sendall(b'{"ok":true,"req":"stale"}\n{"ok":false,"req":"mine"}\n')
        assert send_permit_ipc_line(client, {"op": "close", "req": "mine"}) == {
            "ok": False,
            "req": "mine",
        }
        peer.sendall(b'{"ok":false,"error":"bad request"}\n')
        assert send_permit_ipc_line(client, {"op": "close", "req": "x"})["ok"] is False
    finally:
        client.close()
        peer.close()


def test_permit_server_echoes_request_id_and_revokes_spans_on_disconnect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket

    from hearth_nb.egress_proxy_client import send_permit_ipc_line

    server, token, registry = _start_real_permit_server(tmp_path, monkeypatch)
    try:
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(2.0)
        conn.connect(str(tmp_path / "permit.sock"))
        assert send_permit_ipc_line(conn, {"op": "handoff", "token": token})["ok"] is True
        reply = send_permit_ipc_line(
            conn, {"op": "open_tool", "span_id": "s1", "tool": _TOOL, "hosts": [], "req": "r1"}
        )
        assert reply == {"ok": True, "req": "r1"}
        assert send_permit_ipc_line(
            conn, {"op": "open_tool", "span_id": "s2", "tool": _TOOL, "hosts": [], "req": "r2"}
        )["ok"]
        assert send_permit_ipc_line(conn, {"op": "close", "span_id": "s2", "req": "r3"})["ok"]
        assert registry.active_tool_names() == frozenset({_TOOL})
        conn.close()
        for _ in range(100):
            if not registry.has_active_span():
                break
            __import__("time").sleep(0.02)
        assert registry.has_active_span() is False
    finally:
        _stop_real_permit_server(server)


def test_real_redirect_timeout_after_one_host_registered_closes_permit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from hearth_nb.egress_proxy import PermitRegistry

    server, _token, registry = _start_real_permit_server(tmp_path, monkeypatch)
    monkeypatch.setattr(enforce, "egress_enforce_enabled", lambda: True)
    monkeypatch.setattr(enforce, "_pin_hosts", lambda hosts: frozenset())
    real_redirect = PermitRegistry.redirect

    def _slow_redirect(self, span_id, host):
        if host == "b.example":
            time.sleep(2.6)  # past the client's 2.0s IPC timeout; reply arrives late
        return real_redirect(self, span_id, host)

    monkeypatch.setattr(PermitRegistry, "redirect", _slow_redirect)
    try:
        with pytest.raises(RuntimeError, match="egress proxy refused redirect host"):
            with enforce.tool_enforce_context(_TOOL, declared_hosts=("a.example", "b.example")):
                pass
        assert registry.has_active_span() is False
        assert registry.active_redirect_hosts(frozenset({_TOOL})) == frozenset()
    finally:
        _stop_real_permit_server(server)
    _assert_context_reset()


def test_inherited_fd_close_still_delivered_when_dup_hits_fd_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import errno
    import os

    from hearth_nb.egress_proxy_client import dup_permit_socket_to_fd
    from hearth_nb.egress_proxy_client import mark_inherited_permit_ipc_authenticated_for_tests
    from hearth_nb.egress_proxy_client import permit_ipc_handoff_on_fd
    from hearth_nb.egress_proxy_client import reset_permit_ipc_client_for_tests

    inherited_fd = 21
    server, token, registry = _start_real_permit_server(tmp_path, monkeypatch)
    monkeypatch.setattr(enforce, "egress_enforce_enabled", lambda: True)
    monkeypatch.setattr(enforce, "_pin_hosts", lambda hosts: frozenset())
    try:
        dup_permit_socket_to_fd(inherited_fd)
        permit_ipc_handoff_on_fd(inherited_fd, token)
        monkeypatch.setenv("HEARTH_NB_EGRESS_PERMIT_FD", str(inherited_fd))
        monkeypatch.delenv("HEARTH_NB_EGRESS_PERMIT_HANDOFF_TOKEN", raising=False)
        reset_permit_ipc_client_for_tests()
        mark_inherited_permit_ipc_authenticated_for_tests()
        registered: list[str] = []
        real_redirect = egress_proxy_client.span_redirect

        def _redirect_then_exhaust_fds(span_id, host):
            if host == "b.example":
                def _emfile(fd):
                    raise OSError(errno.EMFILE, "Too many open files")

                monkeypatch.setattr(os, "dup", _emfile)
                return False
            registered.append(host)
            return real_redirect(span_id, host)

        monkeypatch.setattr(egress_proxy_client, "span_redirect", _redirect_then_exhaust_fds)
        with pytest.raises(RuntimeError, match="egress proxy refused redirect host"):
            with enforce.tool_enforce_context(_TOOL, declared_hosts=("a.example", "b.example")):
                pass
        assert registered == ["a.example"]
        assert registry.has_active_span() is False
        assert registry.active_redirect_hosts(frozenset({_TOOL})) == frozenset()
        os.fstat(inherited_fd)
    finally:
        try:
            os.close(inherited_fd)
        except OSError:
            pass
        _stop_real_permit_server(server)
    _assert_context_reset()


def test_user_egress_tool_audit_end_failure_does_not_mask_registration_error(
    proxy: _FakeProxy,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import errno

    from hearth_nb import egress_policy

    real_log = egress_policy.log_tool_phase

    def _log(phase, tool, **kwargs):
        if phase == "end":
            raise OSError(errno.EMFILE, "Too many open files")
        return real_log(phase, tool, **kwargs)

    monkeypatch.setattr(egress_policy, "log_tool_phase", _log)
    proxy.redirect_results["a.example"] = False
    with caplog.at_level("WARNING", logger="hearth_nb.egress_policy"):
        with pytest.raises(RuntimeError, match="egress proxy refused redirect host"):
            with egress_policy.user_egress_tool(_TOOL, declared_hosts=("a.example",)):
                pass
    assert proxy.ops()[-1] == ("close",)
    assert "egress audit end record failed" in caplog.text
    assert egress_policy._TOOL_CALL_ID.get() is None
    _assert_context_reset()


def test_user_egress_tool_audit_end_failure_still_raises_on_success(
    proxy: _FakeProxy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hearth_nb import egress_policy

    real_log = egress_policy.log_tool_phase

    def _log(phase, tool, **kwargs):
        if phase == "end":
            raise OSError("audit log unavailable")
        return real_log(phase, tool, **kwargs)

    monkeypatch.setattr(egress_policy, "log_tool_phase", _log)
    with pytest.raises(OSError, match="audit log unavailable"):
        with egress_policy.user_egress_tool(_TOOL, declared_hosts=("a.example",)):
            pass
    assert proxy.ops()[-1] == ("close",)
    _assert_context_reset()
