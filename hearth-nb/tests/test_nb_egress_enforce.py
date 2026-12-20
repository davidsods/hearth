"""HEA-176 live egress enforce guard (hermetic; no real network)."""

from __future__ import annotations

import asyncio
import socket

import pytest

from hearth_nb.egress_enforce import EgressRefusedError
from hearth_nb.egress_enforce import egress_enforce_enabled
from hearth_nb.egress_enforce import maybe_install_egress_enforce
from hearth_nb.egress_enforce import uninstall_egress_enforce_for_tests
from hearth_nb.egress_hosts import TELEGRAM_API_HOSTS
from hearth_nb.egress_policy import (
    egress_caller_context,
    log_tool_redirect,
    to_thread_with_context,
    user_egress_tool,
)
import hearth_nb.egress_enforce as egress_enforce_mod

# Stock socket hooks, captured before any test swaps in the "past egress guard" stub.
_STOCK_CREATE_CONNECTION = socket.create_connection
_STOCK_SOCKET_CONNECT = socket.socket.connect


@pytest.fixture(autouse=True)
def _guard_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb.egress_proxy_client import reset_permit_ipc_client_for_tests

    monkeypatch.delenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", raising=False)
    monkeypatch.delenv("HEARTH_EGRESS_EVAL_MODE", raising=False)
    monkeypatch.delenv("HEARTH_NB_EGRESS_PERMIT_FD", raising=False)
    monkeypatch.delenv("HEARTH_NB_EGRESS_PERMIT_HANDOFF_TOKEN", raising=False)
    reset_permit_ipc_client_for_tests()
    uninstall_egress_enforce_for_tests()
    yield
    reset_permit_ipc_client_for_tests()
    uninstall_egress_enforce_for_tests()
    # Teardown order: uninstall runs before monkeypatch restores _orig_create_connection,
    # so it can copy the stub onto socket.create_connection. Put the stock hooks back.
    socket.create_connection = _STOCK_CREATE_CONNECTION
    socket.socket.connect = _STOCK_SOCKET_CONNECT


def _fake_getaddrinfo(ip_by_host: dict[str, list[str]]):
    def _getaddrinfo(host: str, port: object, *args: object, **kwargs: object) -> list[tuple]:
        canonical = host.strip().lower().rstrip(".")
        addrs = ip_by_host.get(canonical, [])
        if not addrs:
            raise OSError(f"no addrinfo for {host!r}")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (addr, 0)) for addr in addrs]

    return _getaddrinfo


def _stop_after_guard(monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, ...]]:
    seen: list[tuple[object, ...]] = []

    def _fake(*args: object, **kwargs: object) -> None:
        seen.append(args)
        raise OSError("past egress guard")

    maybe_install_egress_enforce()
    monkeypatch.setattr(egress_enforce_mod, "_orig_create_connection", _fake)
    return seen


def test_tool_context_resets_when_proxy_registration_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_EGRESS_PERMIT_SOCKET", "/nonexistent/hearth-egress-permit.sock")
    from hearth_nb.egress_enforce import active_proxy_span_id

    with pytest.raises(RuntimeError, match="egress proxy refused"):
        with user_egress_tool("research_web_page", declared_hosts=("example.com",)):
            pass
    assert egress_enforce_mod._ACTIVE_TOOL.get() is None
    assert active_proxy_span_id() is None


def test_enforce_flag_default_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", raising=False)
    assert egress_enforce_enabled() is False
    assert maybe_install_egress_enforce() is False
    assert egress_enforce_mod._guard_installed is False


def test_guard_not_installed_when_flag_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", "0")
    assert maybe_install_egress_enforce() is False
    assert egress_enforce_mod._guard_installed is False


def test_declared_host_allowed_inside_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", "1")
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo({"example.com": ["203.0.113.10"]}))
    seen = _stop_after_guard(monkeypatch)
    with user_egress_tool("research_web_page", declared_hosts=("example.com",)):
        with pytest.raises(OSError, match="past egress guard"):
            socket.create_connection(("example.com", 443), timeout=0.01)
    assert seen


def test_undeclared_host_refused_inside_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", "1")
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo({"example.com": ["203.0.113.10"]}))
    _stop_after_guard(monkeypatch)
    with user_egress_tool("research_web_page", declared_hosts=("example.com",)):
        with pytest.raises(EgressRefusedError, match="not declared for tool"):
            socket.create_connection(("evil.test", 443), timeout=0.01)


def test_undeclared_hostname_with_allowlisted_ip_refused_inside_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host scoping denies a hostname that resolves to an IP pinned for another host (HEA-242)."""
    monkeypatch.setenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", "1")
    shared_ip = "149.154.167.220"
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({
            "duckduckgo.com": [shared_ip],
            "not-in-span.evil": [shared_ip],
        }),
    )
    _stop_after_guard(monkeypatch)
    with user_egress_tool("research_web_page", declared_hosts=("duckduckgo.com",)):
        with pytest.raises(EgressRefusedError, match="not declared for tool"):
            socket.create_connection(("not-in-span.evil", 443), timeout=0.01)


def test_outside_span_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", "1")
    _stop_after_guard(monkeypatch)
    with pytest.raises(EgressRefusedError, match="outside a declared"):
        socket.create_connection(("203.0.113.99", 443), timeout=0.01)


def test_ollama_allowed_outside_span(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", "1")
    seen = _stop_after_guard(monkeypatch)
    with pytest.raises(OSError, match="past egress guard"):
        socket.create_connection(("127.0.0.1", 11434), timeout=0.01)
    assert seen


def test_telegram_ip_allowed_with_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", "1")
    tg_ip = "149.154.166.110"
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"api.telegram.org": [tg_ip]}),
    )
    seen = _stop_after_guard(monkeypatch)
    with egress_caller_context("telegram"):
        with pytest.raises(OSError, match="past egress guard"):
            socket.create_connection((tg_ip, 443), timeout=0.01)
    assert seen


def test_redirect_to_undeclared_host_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", "1")
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo(
            {
                "example.com": ["203.0.113.10"],
                "cdn.evil.test": ["203.0.113.66"],
            }
        ),
    )
    _stop_after_guard(monkeypatch)
    with user_egress_tool("research_web_page", declared_hosts=("example.com",)):
        with pytest.raises(EgressRefusedError, match="not declared"):
            socket.create_connection(("cdn.evil.test", 443), timeout=0.01)


def test_logged_redirect_allows_follow_up_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", "1")
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo(
            {
                "example.com": ["203.0.113.10"],
                "cdn.example.com": ["203.0.113.20"],
            }
        ),
    )
    seen = _stop_after_guard(monkeypatch)
    with user_egress_tool("research_web_page", declared_hosts=("example.com",)):
        log_tool_redirect("research_web_page", "example.com", "cdn.example.com")
        with pytest.raises(OSError, match="past egress guard"):
            socket.create_connection(("cdn.example.com", 443), timeout=0.01)
    assert seen


def test_status_getme_declares_telegram_egress(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", "1")
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"api.telegram.org": ["149.154.166.110"]}),
    )
    seen = _stop_after_guard(monkeypatch)

    from hearth_nb.status_cli import _telegram_getme

    probe = "000000000:FAKE_TOKEN_NOT_REAL"

    def _urlopen(_url: object, timeout: float = 10) -> object:
        try:
            socket.create_connection(("api.telegram.org", 443), timeout=0.01)
        except OSError as exc:
            if "past egress guard" not in str(exc):
                raise
        raise OSError("past egress guard")

    monkeypatch.setattr("hearth_nb.test_bot_token.urllib.request.urlopen", _urlopen)
    detail = asyncio.run(_telegram_getme(probe))
    assert seen
    assert detail.ok is False
    assert probe not in detail.detail


def test_explicit_token_file_getme_declares_telegram_egress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", "1")
    monkeypatch.setenv("HEARTH_ALLOWED_TEST_BOT_IDS", "111:hearth_test_davidsods_bot")
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"api.telegram.org": ["149.154.166.110"]}),
    )
    seen = _stop_after_guard(monkeypatch)
    probe = "000000000:FAKE_TOKEN_NOT_REAL"

    def _urlopen(_url: object, timeout: float = 10) -> object:
        socket.create_connection(("api.telegram.org", 443), timeout=0.01)
        raise OSError("past egress guard")

    monkeypatch.setattr("hearth_nb.test_bot_token.urllib.request.urlopen", _urlopen)
    from hearth_nb.test_bot_token import verify_test_bot_token

    with pytest.raises(RuntimeError, match="did not confirm") as caught:
        verify_test_bot_token(probe)
    assert seen
    assert probe not in str(caught.value)


def test_asyncio_run_user_egress_tool_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", "1")
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo({"example.com": ["203.0.113.10"]}))
    _stop_after_guard(monkeypatch)

    async def _run() -> None:
        with user_egress_tool("research_web_page", declared_hosts=("example.com",)):
            with pytest.raises(OSError, match="past egress guard"):
                await to_thread_with_context(
                    socket.create_connection,
                    ("example.com", 443),
                    0.01,
                )

    asyncio.run(_run())