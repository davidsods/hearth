"""Live egress connect guard for hearth-nb (HEA-176; stdlib only).

Patches ``socket.create_connection`` and ``socket.socket.connect`` once when
``HEARTH_NB_EGRESS_ENFORCE_ENABLED`` is on. No suitable small MIT/Apache/BSD
library targets CPython's mixed httpx/httpcore/socket paths uniformly; we mirror
the summarize policy in ``egress_policy`` instead of taking a dependency.
"""

from __future__ import annotations

import contextvars
import os
import socket
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from hearth_nb.flags import flag_env_value
from hearth_nb.egress_hosts import SEARCH_WEB_BACKEND_HOSTS
from hearth_nb.egress_hosts import TELEGRAM_API_HOSTS
from hearth_nb.egress_hosts import normalize_egress_host
from hearth_nb.egress_policy import (
    CHANNEL_EGRESS,
    _ALLOWED_OLLAMA,
    _labels_match_declared,
    _loopback_connect_allowed,
    _resolve_host_ips,
    _tool_destination_allowed,
    egress_eval_mode_enabled,
    is_model_provider_host,
    peek_egress_caller_for_connect,
    user_egress_tool_allowed,
)

_ENFORCE_ENV = "HEARTH_NB_EGRESS_ENFORCE_ENABLED"

_orig_create_connection: Any = None
_orig_socket_connect: Any = None
_guard_installed = False

_LIVE_IP_CACHE: dict[str, frozenset[str]] = {}


class EgressRefusedError(OSError):
    """Outbound connect blocked by the hearth-nb egress guard."""


@dataclass
class _LiveToolSpan:
    tool: str
    declared_hosts: frozenset[str]
    redirect_hosts: set[str] = field(default_factory=set)
    pinned_ips: frozenset[str] = frozenset()
    ips_pinned_at_open: bool = True
    local_only: bool = False


@dataclass(frozen=True)
class _LiveChannelSpan:
    channel: str
    declared_hosts: frozenset[str]
    pinned_ips: frozenset[str]


_ACTIVE_TOOL: contextvars.ContextVar[_LiveToolSpan | None] = contextvars.ContextVar(
    "hearth_nb_egress_enforce_tool",
    default=None,
)
_ACTIVE_CHANNEL: contextvars.ContextVar[_LiveChannelSpan | None] = contextvars.ContextVar(
    "hearth_nb_egress_enforce_channel",
    default=None,
)
_ACTIVE_PROXY_SPAN_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "hearth_nb_egress_proxy_span_id",
    default=None,
)


def egress_enforce_enabled() -> bool:
    return flag_env_value(_ENFORCE_ENV)


def maybe_install_egress_enforce() -> bool:
    """Install connect guard when ``HEARTH_NB_EGRESS_ENFORCE_ENABLED`` is on."""
    if not egress_enforce_enabled():
        return False
    return _install_guard()


def active_proxy_span_id() -> str | None:
    return _ACTIVE_PROXY_SPAN_ID.get()


def _proxy_ipc_enabled() -> bool:
    from hearth_nb.egress_proxy_client import permit_ipc_configured

    return permit_ipc_configured()


def _register_tool_span_proxy(span_id: str, tool: str, declared_hosts: Iterable[str] | None) -> None:
    if not _proxy_ipc_enabled():
        return
    from hearth_nb.egress_hosts import normalize_egress_host
    from hearth_nb.egress_proxy_client import span_open_tool
    from hearth_nb.egress_proxy_client import span_redirect
    from hearth_nb.egress_proxy_policy import browser_redirect_tool_names
    from hearth_nb.egress_proxy_policy import research_redirect_tool_names

    hosts = list(declared_hosts or ())
    if not span_open_tool(span_id, tool, hosts):
        raise RuntimeError("egress proxy refused tool span permit request")
    if tool not in research_redirect_tool_names() | browser_redirect_tool_names():
        return
    for raw in hosts:
        label = normalize_egress_host(str(raw))
        if not label:
            continue
        if not span_redirect(span_id, label):
            raise RuntimeError("egress proxy refused redirect host")


def _register_channel_span_proxy(
    span_id: str,
    channel: str,
    declared_hosts: Iterable[str],
) -> None:
    if not _proxy_ipc_enabled():
        return
    from hearth_nb.egress_proxy_client import span_open_channel

    if not span_open_channel(span_id, channel, declared_hosts):
        raise RuntimeError("egress proxy refused channel span permit request")


def _close_proxy_span(span_id: str) -> None:
    if not _proxy_ipc_enabled():
        return
    from hearth_nb.egress_proxy_client import span_close

    if span_close(span_id):
        return
    span_close(span_id)


def _close_proxy_span_quietly(span_id: str) -> None:
    """Best-effort permit close that never masks the caller's error (HEA-357)."""
    try:
        _close_proxy_span(span_id)
    except Exception:
        pass


def uninstall_egress_enforce_for_tests() -> None:
    """Restore stock socket hooks (hermetic tests only)."""
    global _guard_installed
    if not _guard_installed:
        return
    assert _orig_create_connection is not None
    assert _orig_socket_connect is not None
    socket.create_connection = _orig_create_connection
    socket.socket.connect = _orig_socket_connect
    _guard_installed = False


def _install_guard() -> bool:
    global _guard_installed, _orig_create_connection, _orig_socket_connect
    if _guard_installed:
        return True
    _orig_create_connection = socket.create_connection
    _orig_socket_connect = socket.socket.connect
    socket.create_connection = _guarded_create_connection
    socket.socket.connect = _guarded_socket_connect
    _guard_installed = True
    return True


def _peer_from_address(address: object) -> tuple[str, int] | None:
    if isinstance(address, tuple) and len(address) >= 2:
        host, port = address[0], address[1]
        if isinstance(host, str) and isinstance(port, int):
            return host, port
    return None


def _policy_tool_span(live: _LiveToolSpan):
    from hearth_nb.egress_policy import _ToolCallSpan

    declared = (
        frozenset(SEARCH_WEB_BACKEND_HOSTS)
        if live.tool == "search_web"
        else frozenset(live.declared_hosts)
    )
    return _ToolCallSpan(
        call_id="live",
        tool=live.tool,
        root_pid=0,
        start=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
        end=None,
        declared_hosts=declared,
        redirect_hosts=frozenset(live.redirect_hosts),
        pinned_ips=live.pinned_ips,
        ips_pinned_at_open=live.ips_pinned_at_open,
        local_only=live.local_only,
    )


def _refuse_egress_connect(label: str, port: int, message: str) -> None:
    from hearth_nb.egress_logger import append_egress_record
    import os as _os

    append_egress_record(
        {
            "kind": "egress_blocked",
            "host": label,
            "port": port,
            "layer": "enforce",
            "detail": message,
            "pid": _os.getpid(),
            "source": "audit-hook",
            "engine": "nb",
        }
    )
    raise EgressRefusedError(message)


def _assert_connect_allowed(host: str, port: int) -> None:
    label = normalize_egress_host(host)
    labels = [label]
    if (label, port) in _ALLOWED_OLLAMA:
        return
    if is_model_provider_host(label):
        _refuse_egress_connect(
            label,
            port,
            f"egress refused: model-provider host {label}:{port} is not permitted",
        )
    if egress_eval_mode_enabled():
        if _loopback_connect_allowed(label, port, labels):
            return
        _refuse_egress_connect(
            label,
            port,
            f"egress refused: non-loopback egress blocked in eval mode ({label}:{port})",
        )
    tool_live = _ACTIVE_TOOL.get()
    if tool_live is not None:
        if _loopback_connect_allowed(label, port, labels):
            return
        if _tool_destination_allowed(_policy_tool_span(tool_live), labels, _LIVE_IP_CACHE):
            return
        _refuse_egress_connect(
            label,
            port,
            f"egress refused: {label}:{port} is not declared for tool {tool_live.tool!r}",
        )
    if _loopback_connect_allowed(label, port, labels):
        return
    channel_live = _ACTIVE_CHANNEL.get()
    if channel_live is not None and _labels_match_declared(
        labels,
        channel_live.declared_hosts,
        channel_live.pinned_ips,
    ):
        return
    caller = peek_egress_caller_for_connect(label, port)
    if caller == "telegram":
        for item in labels:
            if item in TELEGRAM_API_HOSTS:
                return
        pinned_tg = frozenset()
        for tg_host in TELEGRAM_API_HOSTS:
            pinned_tg = pinned_tg | _resolve_host_ips(tg_host)
        if _labels_match_declared(labels, TELEGRAM_API_HOSTS, pinned_tg):
            return
    if channel_live is not None and channel_live.channel == "telegram":
        if _labels_match_declared(labels, channel_live.declared_hosts, channel_live.pinned_ips):
            return
    _refuse_egress_connect(
        label,
        port,
        f"egress refused: outbound connect to {label}:{port} outside a declared tool or channel span",
    )


def _guarded_socket_connect(self: socket.socket, address: object) -> None:
    if self.family not in (socket.AF_INET, socket.AF_INET6):
        assert _orig_socket_connect is not None
        return _orig_socket_connect(self, address)
    peer = _peer_from_address(address)
    if peer is not None:
        _assert_connect_allowed(peer[0], peer[1])
    assert _orig_socket_connect is not None
    return _orig_socket_connect(self, address)


def _guarded_create_connection(*args: Any, **kwargs: Any) -> socket.socket:
    address = args[0] if args else kwargs.get("address")
    peer = _peer_from_address(address)
    if peer is not None:
        _assert_connect_allowed(peer[0], peer[1])
    assert _orig_create_connection is not None
    return _orig_create_connection(*args, **kwargs)


def _declared_hosts_for_tool(tool: str, declared_hosts: Iterable[str] | None) -> frozenset[str]:
    if tool == "search_web":
        return frozenset(SEARCH_WEB_BACKEND_HOSTS)
    hosts = {normalize_egress_host(h) for h in (declared_hosts or ()) if normalize_egress_host(h)}
    return frozenset(hosts)


def _pin_hosts(hosts: frozenset[str]) -> frozenset[str]:
    pinned: set[str] = set()
    for host in hosts:
        pinned.update(_resolve_host_ips(host))
    return frozenset(pinned)


@contextmanager
def _tool_enforce_context(
    tool: str,
    *,
    declared_hosts: Iterable[str] | None,
    local_only: bool,
) -> Iterator[None]:
    if not user_egress_tool_allowed(tool):
        raise ValueError(f"bad egress tool {tool!r}")
    effective = frozenset() if local_only else _declared_hosts_for_tool(tool, declared_hosts)
    span = _LiveToolSpan(
        tool=tool,
        declared_hosts=effective,
        pinned_ips=_pin_hosts(effective),
        ips_pinned_at_open=True,
        local_only=local_only,
    )
    span_id = uuid.uuid4().hex
    span_token = _ACTIVE_TOOL.set(span)
    proxy_token = _ACTIVE_PROXY_SPAN_ID.set(span_id)
    # Set before the request: a timed-out or partial registration may still
    # have opened the proxy permit, so always close it (HEA-357).
    permit_requested = False
    try:
        if not local_only:
            permit_requested = True
            _register_tool_span_proxy(span_id, tool, declared_hosts)
        yield
    finally:
        try:
            if permit_requested:
                _close_proxy_span_quietly(span_id)
        finally:
            _ACTIVE_PROXY_SPAN_ID.reset(proxy_token)
            _ACTIVE_TOOL.reset(span_token)


@contextmanager
def _channel_enforce_context(
    channel: str,
    *,
    declared_hosts: Iterable[str],
) -> Iterator[None]:
    if channel not in CHANNEL_EGRESS:
        raise ValueError(f"unknown egress channel {channel!r}")
    hosts = frozenset(
        normalize_egress_host(h) for h in declared_hosts if normalize_egress_host(h)
    )
    span = _LiveChannelSpan(
        channel=channel,
        declared_hosts=hosts,
        pinned_ips=_pin_hosts(hosts),
    )
    span_id = uuid.uuid4().hex
    channel_token = _ACTIVE_CHANNEL.set(span)
    proxy_token = _ACTIVE_PROXY_SPAN_ID.set(span_id)
    try:
        _register_channel_span_proxy(span_id, channel, declared_hosts)
        yield
    finally:
        try:
            _close_proxy_span_quietly(span_id)
        finally:
            _ACTIVE_PROXY_SPAN_ID.reset(proxy_token)
            _ACTIVE_CHANNEL.reset(channel_token)


@contextmanager
def tool_enforce_context(
    tool: str,
    *,
    declared_hosts: Iterable[str] | None,
    local_only: bool = False,
) -> Iterator[None]:
    if not egress_enforce_enabled():
        yield
        return
    with _tool_enforce_context(tool, declared_hosts=declared_hosts, local_only=local_only):
        yield


@contextmanager
def channel_enforce_context(
    channel: str,
    *,
    declared_hosts: Iterable[str],
) -> Iterator[None]:
    if not egress_enforce_enabled():
        yield
        return
    with _channel_enforce_context(channel, declared_hosts=declared_hosts):
        yield


def note_tool_redirect(tool: str, to_host: str) -> None:
    if not egress_enforce_enabled():
        return
    live = _ACTIVE_TOOL.get()
    if live is None or live.tool != tool or live.local_only:
        return
    dst = normalize_egress_host(to_host)
    if not dst:
        return
    live.redirect_hosts.add(dst)
    live.pinned_ips = live.pinned_ips | _resolve_host_ips(dst)
    if _proxy_ipc_enabled():
        from hearth_nb.egress_proxy_client import span_redirect

        span_id = _ACTIVE_PROXY_SPAN_ID.get()
        if not span_id or not span_redirect(span_id, dst):
            raise RuntimeError("egress proxy refused redirect host")

