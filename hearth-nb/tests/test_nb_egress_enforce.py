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


@pytest.fixture(autouse=True)
def _guard_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", raising=False)
    monkeypatch.delenv("HEARTH_EGRESS_EVAL_MODE", raising=False)
    uninstall_egress_enforce_for_tests()
    yield
    uninstall_egress_enforce_for_tests()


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