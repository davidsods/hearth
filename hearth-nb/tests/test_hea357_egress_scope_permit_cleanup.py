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
