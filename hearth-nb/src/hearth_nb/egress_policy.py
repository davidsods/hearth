"""Egress summarize policy and tool markers for hearth-nb (HEA-158/163/161/164; stdlib only).

Declared egress hostnames are resolved with ``socket.getaddrinfo`` when a tool
span opens; summarize matches sampler rows against that call-time IP set (and the
hostnames). Logs without ``egress_resolved_ips`` on the tool-start row fall back
to summarize-time resolution (pre-HEA-164 behavior).
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import ipaddress
import json
import os
import secrets
import socket
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

from hearth_nb.flags import BROWSER_ACTION_TOOLS, flag_env_value, nb_browser_actions_enabled
from hearth_nb.egress_hosts import SEARCH_WEB_BACKEND_HOSTS
from hearth_nb.egress_hosts import TELEGRAM_API_HOSTS
from hearth_nb.egress_hosts import normalize_egress_host

_T = TypeVar("_T")

USER_EGRESS_TOOLS = frozenset({
    "search_web",
    "research_web_page",
    "weather_lookup",
    "browser_open",
    "browser_read",
    "browser_extract",
    "browser_find_links",
    "google_oauth",
    "gmail_read_recent",
    "google_calendar_read",
})
# CLI spans with no declared hosts. ``run_shortcut`` can still reach the network;
# see ``SHORTCUT_EGRESS_NOTE``. The frozenset name is historical.
SHORTCUT_EGRESS_NOTE = (
    "run_shortcut can reach the network because the shortcut itself may send "
    "messages, open URLs, or call other apps. An empty host list does not mean "
    "the run stayed on-device."
)
MAPKIT_DIRECTIONS_EGRESS_NOTE = (
    "travel_time and search_nearby invoke the mapkit-directions helper, which may "
    "reach Apple Maps. An empty host list does not mean the run stayed on-device."
)
LOCAL_ONLY_EGRESS_TOOLS = frozenset({
    "list_shortcuts",
    "run_shortcut",
    "travel_time",
    "search_nearby",
})
TRACKED_EGRESS_TOOLS = USER_EGRESS_TOOLS | LOCAL_ONLY_EGRESS_TOOLS
_APPROVED_BROWSER_EGRESS = contextvars.ContextVar("approved_browser_egress", default=("", ""))


def user_egress_tool_allowed(tool: str) -> bool:
    return tool in USER_EGRESS_TOOLS or (
        tool in BROWSER_ACTION_TOOLS and tool == _APPROVED_BROWSER_EGRESS.get()[0] and nb_browser_actions_enabled()
    )


def _tracked_egress_tool(tool: str) -> bool:
    return tool in TRACKED_EGRESS_TOOLS or user_egress_tool_allowed(tool)


CHANNEL_EGRESS = frozenset({"telegram"})
_SAMPLER_CALLER_WINDOW = timedelta(seconds=5)
_EGRESS_ENV = "HEARTH_EGRESS_LOG"
_EGRESS_EVAL_ENV = "HEARTH_EGRESS_EVAL_MODE"
_ALLOWED_OLLAMA = frozenset({("127.0.0.1", 11434), ("::1", 11434)})
_MODEL_PROVIDER_EXACT = frozenset({
    "api.openai.com",
    "api.anthropic.com",
    "generativelanguage.googleapis.com",
    "openrouter.ai",
    "api.x.ai",
})
_MODEL_PROVIDER_SUFFIXES = (".openai.azure.com", ".openrouter.ai")

_TOOL_CALL_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "hearth_nb_tool_call_id",
    default=None,
)
_EGRESS_CALLER: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "hearth_nb_egress_caller",
    default=None,
)
_EGRESS_STACK_SKIP = frozenset({
    "hearth_nb.egress_logger",
    "hearth_nb.egress_policy",
})
_TELEGRAM_CALLER_MODULES_EXACT = frozenset({
    "telegram",
    "hearth_nb.channels.telegram",
    "nanobot.channels.telegram",
})
_TELEGRAM_CALLER_MODULE_PREFIXES = (
    "telegram.",
    "nanobot.channels.telegram.",
)
_TELEGRAM_API_RESOLVED_IPS: frozenset[str] | None = None


def _telegram_api_resolved_ips() -> frozenset[str]:
    """Pinned IPs for ``api.telegram.org`` (call-time DNS; used for IP-only connects)."""
    global _TELEGRAM_API_RESOLVED_IPS
    if _TELEGRAM_API_RESOLVED_IPS is None:
        ips: set[str] = set()
        for host in TELEGRAM_API_HOSTS:
            ips.update(_resolve_host_ips(host))
        _TELEGRAM_API_RESOLVED_IPS = frozenset(ips)
    return _TELEGRAM_API_RESOLVED_IPS


def module_indicates_telegram_egress_caller(mod: str) -> bool:
    """True when ``mod`` is telegram channel/API client code (boundary-safe, not telegram_foo)."""
    if mod in _TELEGRAM_CALLER_MODULES_EXACT:
        return True
    return any(mod.startswith(prefix) for prefix in _TELEGRAM_CALLER_MODULE_PREFIXES)


def current_tool_call_id() -> str | None:
    return _TOOL_CALL_ID.get()


def current_egress_caller() -> str | None:
    return _EGRESS_CALLER.get()


@contextmanager
def egress_caller_context(caller: str) -> Iterator[None]:
    if caller not in CHANNEL_EGRESS:
        raise ValueError(f"unknown egress caller {caller!r}")
    token = _EGRESS_CALLER.set(caller)
    try:
        yield
    finally:
        _EGRESS_CALLER.reset(token)


def infer_egress_caller_from_stack() -> str | None:
    """Map socket.connect stacks from python-telegram-bot / channel code to ``telegram``."""
    for frame_info in inspect.stack()[2:]:
        mod = frame_info.frame.f_globals.get("__name__") or ""
        if not isinstance(mod, str) or mod in _EGRESS_STACK_SKIP:
            continue
        if module_indicates_telegram_egress_caller(mod):
            return "telegram"
    return None


def peek_egress_caller() -> str | None:
    explicit = current_egress_caller()
    if explicit:
        return explicit
    return infer_egress_caller_from_stack()


def peek_egress_caller_for_connect(host: str, port: int) -> str | None:
    """Context override, else stack inference for likely Telegram API connects."""
    explicit = current_egress_caller()
    if explicit:
        return explicit
    if (normalize_egress_host(host), port) in _ALLOWED_OLLAMA:
        return None
    label = normalize_egress_host(host)
    if label not in TELEGRAM_API_HOSTS and label not in _telegram_api_resolved_ips():
        return None
    return infer_egress_caller_from_stack()


@dataclass(frozen=True)
class _ToolCallSpan:
    call_id: str
    tool: str
    root_pid: int
    start: datetime
    end: datetime | None
    declared_hosts: frozenset[str]
    redirect_hosts: frozenset[str]
    pinned_ips: frozenset[str]
    ips_pinned_at_open: bool
    local_only: bool = False


@dataclass(frozen=True)
class _ChannelSpan:
    call_id: str
    channel: str
    root_pid: int
    start: datetime
    end: datetime | None
    declared_hosts: frozenset[str]
    pinned_ips: frozenset[str]


def log_tool_phase(
    phase: str,
    tool: str,
    *,
    call_id: str,
    pid: int | None = None,
    egress_hosts: Iterable[str] | None = None,
    local_only: bool = False,
) -> None:
    if phase not in {"start", "end"} or not _tracked_egress_tool(tool):
        raise ValueError(f"bad tool phase {phase!r} / {tool!r}")
    if not call_id.strip():
        raise ValueError("call_id required")
    raw = os.environ.get(_EGRESS_ENV, "").strip()
    if not raw:
        return
    path = Path(raw).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    record: dict[str, object] = {
        "kind": "tool",
        "phase": phase,
        "tool": tool,
        "tool_call_id": call_id,
        "pid": os.getpid() if pid is None else pid,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "engine": "nb",
    }
    if phase == "start" and local_only:
        record["local_only"] = True
    elif phase == "start" and egress_hosts is not None:
        hosts = sorted({normalize_egress_host(h) for h in egress_hosts if normalize_egress_host(h)})
        if hosts:
            record["egress_hosts"] = hosts
            pinned: set[str] = set()
            for host in hosts:
                pinned.update(_resolve_host_ips(host))
            record["egress_resolved_ips"] = sorted(pinned)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, separators=(",", ":")) + "\n")


def log_tool_redirect(tool: str, from_host: str, to_host: str) -> None:
    if tool in BROWSER_ACTION_TOOLS:
        return  # An approved action grants one destination for the whole span.
    if not user_egress_tool_allowed(tool):
        raise ValueError(f"bad tool redirect {tool!r}")
    call_id = current_tool_call_id()
    if not call_id:
        return
    src = normalize_egress_host(from_host)
    dst = normalize_egress_host(to_host)
    if not src or not dst:
        return
    from hearth_nb.egress_enforce import note_tool_redirect as _enforce_redirect

    _enforce_redirect(tool, dst)
    raw = os.environ.get(_EGRESS_ENV, "").strip()
    if not raw:
        return
    path = Path(raw).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    record: dict[str, object] = {
        "kind": "tool",
        "phase": "redirect",
        "tool": tool,
        "tool_call_id": call_id,
        "from_host": src,
        "to_host": dst,
        "pid": os.getpid(),
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "engine": "nb",
    }
    pinned = _resolve_host_ips(dst)
    if pinned:
        record["egress_resolved_ips"] = sorted(pinned)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, separators=(",", ":")) + "\n")


def log_channel_phase(
    phase: str,
    channel: str,
    *,
    call_id: str,
    pid: int | None = None,
    egress_hosts: Iterable[str] | None = None,
) -> None:
    if phase not in {"start", "end"} or channel not in CHANNEL_EGRESS:
        raise ValueError(f"bad channel phase {phase!r} / {channel!r}")
    if not call_id.strip():
        raise ValueError("call_id required")
    raw = os.environ.get(_EGRESS_ENV, "").strip()
    if not raw:
        return
    path = Path(raw).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    record: dict[str, object] = {
        "kind": "channel",
        "phase": phase,
        "channel": channel,
        "tool_call_id": call_id,
        "pid": os.getpid() if pid is None else pid,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "engine": "nb",
    }
    if phase == "start" and egress_hosts is not None:
        hosts = sorted({normalize_egress_host(h) for h in egress_hosts if normalize_egress_host(h)})
        if hosts:
            record["egress_hosts"] = hosts
            pinned: set[str] = set()
            for host in hosts:
                pinned.update(_resolve_host_ips(host))
            record["egress_resolved_ips"] = sorted(pinned)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, separators=(",", ":")) + "\n")


@asynccontextmanager
async def channel_egress_lifecycle(
    channel: str,
    *,
    egress_hosts: Iterable[str],
) -> AsyncIterator[None]:
    call_id = secrets.token_hex(8)
    from hearth_nb.egress_enforce import channel_enforce_context

    log_channel_phase(
        "start",
        channel,
        call_id=call_id,
        egress_hosts=egress_hosts,
    )
    with channel_enforce_context(channel, declared_hosts=egress_hosts):
        try:
            yield
        finally:
            log_channel_phase("end", channel, call_id=call_id)


@contextmanager
def tool_call_id_context() -> Iterator[str]:
    """Bind ``tool_call_id`` for audit-hook attribution without a web-tool phase."""
    call_id = secrets.token_hex(8)
    token = _TOOL_CALL_ID.set(call_id)
    try:
        yield call_id
    finally:
        _TOOL_CALL_ID.reset(token)


@contextmanager
def user_egress_tool(
    tool: str,
    *,
    declared_hosts: Iterable[str] | None = None,
) -> Iterator[None]:
    from hearth_nb.egress_enforce import tool_enforce_context
    from hearth_nb.research_fixture import research_fixture_active

    if tool in BROWSER_ACTION_TOOLS:
        if not user_egress_tool_allowed(tool):
            raise ValueError(f"bad egress tool {tool!r}")
        declared_hosts = (_APPROVED_BROWSER_EGRESS.get()[1],)

    # Fixture web calls keep the tool span without DNS pinning or a proxy permit.
    local_only = tool in {"search_web", "research_web_page"} and research_fixture_active()
    call_id = secrets.token_hex(8)
    if local_only:
        log_tool_phase("start", tool, call_id=call_id, local_only=True)
    else:
        log_tool_phase("start", tool, call_id=call_id, egress_hosts=declared_hosts)
    token = _TOOL_CALL_ID.set(call_id)
    try:
        with tool_enforce_context(tool, declared_hosts=declared_hosts, local_only=local_only):
            yield
    finally:
        _TOOL_CALL_ID.reset(token)
        log_tool_phase("end", tool, call_id=call_id)


@contextmanager
def local_only_egress_tool(tool: str) -> Iterator[None]:
    """Record a subprocess CLI tool span with no declared egress hosts.

    ``list_shortcuts`` only reads names on this Mac. ``run_shortcut`` can reach the network
    because the shortcut itself may send messages, open URLs, or call other apps.
    ``travel_time`` / ``search_nearby`` may reach Apple Maps via the MapKit helper.
    An empty host list does not mean the run stayed on-device.
    """
    if tool not in LOCAL_ONLY_EGRESS_TOOLS:
        raise ValueError(
            f"{tool!r} is not a subprocess CLI tool span "
            f"({SHORTCUT_EGRESS_NOTE} {MAPKIT_DIRECTIONS_EGRESS_NOTE})"
        )
    call_id = secrets.token_hex(8)
    log_tool_phase("start", tool, call_id=call_id, egress_hosts=())
    token = _TOOL_CALL_ID.set(call_id)
    try:
        yield
    finally:
        _TOOL_CALL_ID.reset(token)
        log_tool_phase("end", tool, call_id=call_id)


async def to_thread_with_context(func: Callable[..., _T], /, *args: Any, **kwargs: Any) -> _T:
    """Run sync work on a thread pool worker with the current contextvars."""
    ctx = contextvars.copy_context()
    return await asyncio.to_thread(ctx.run, func, *args, **kwargs)


def _parse_ts(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def egress_eval_mode_enabled() -> bool:
    return flag_env_value(_EGRESS_EVAL_ENV)


def is_model_provider_host(label: str) -> bool:
    host = label.strip().lower().rstrip(".")
    if not host:
        return False
    if host in _MODEL_PROVIDER_EXACT:
        return True
    return any(host.endswith(suffix) for suffix in _MODEL_PROVIDER_SUFFIXES)


def _load_tool_spans(rows: Iterable[dict[str, object]]) -> dict[str, _ToolCallSpan]:
    spans: dict[str, _ToolCallSpan] = {}
    for row in rows:
        if row.get("kind") != "tool":
            continue
        phase = row.get("phase")
        tool = row.get("tool")
        call_id = row.get("tool_call_id")
        pid = row.get("pid")
        ts = _parse_ts(str(row.get("ts") or ""))
        if (
            phase not in {"start", "end", "redirect"}
            or not isinstance(tool, str)
            or not isinstance(call_id, str)
            or not isinstance(pid, int)
            or not (_tracked_egress_tool(tool) or (tool in BROWSER_ACTION_TOOLS and nb_browser_actions_enabled()))
            or ts is None
        ):
            continue
        if phase == "redirect":
            existing = spans.get(call_id)
            if existing is None or existing.tool != tool:
                continue
            to_host = row.get("to_host")
            if not isinstance(to_host, str) or not to_host.strip():
                continue
            redirect_hosts = existing.redirect_hosts | {
                normalize_egress_host(to_host),
            }
            pinned = existing.pinned_ips | _pinned_ips_from_row(row)
            spans[call_id] = _ToolCallSpan(
                call_id,
                tool,
                pid,
                existing.start,
                existing.end,
                existing.declared_hosts,
                redirect_hosts,
                pinned,
                existing.ips_pinned_at_open,
                existing.local_only,
            )
            continue
        if phase == "start":
            declared = _declared_hosts_from_row(row)
            pinned = _pinned_ips_from_row(row)
            spans[call_id] = _ToolCallSpan(
                call_id,
                tool,
                pid,
                ts,
                None,
                declared,
                frozenset(),
                pinned,
                "egress_resolved_ips" in row,
                row.get("local_only") is True,
            )
            continue
        existing = spans.get(call_id)
        if existing is None or existing.tool != tool:
            continue
        spans[call_id] = _ToolCallSpan(
            call_id,
            tool,
            pid,
            existing.start,
            ts,
            existing.declared_hosts,
            existing.redirect_hosts,
            existing.pinned_ips,
            existing.ips_pinned_at_open,
            existing.local_only,
        )
    return spans


def _load_channel_spans(rows: Iterable[dict[str, object]]) -> dict[str, _ChannelSpan]:
    spans: dict[str, _ChannelSpan] = {}
    for row in rows:
        if row.get("kind") != "channel":
            continue
        phase = row.get("phase")
        channel = row.get("channel")
        call_id = row.get("tool_call_id")
        pid = row.get("pid")
        ts = _parse_ts(str(row.get("ts") or ""))
        if (
            phase not in {"start", "end"}
            or not isinstance(channel, str)
            or channel not in CHANNEL_EGRESS
            or not isinstance(call_id, str)
            or not isinstance(pid, int)
            or ts is None
        ):
            continue
        if phase == "start":
            declared = _declared_hosts_from_row(row)
            pinned = _pinned_ips_from_row(row)
            spans[call_id] = _ChannelSpan(
                call_id,
                channel,
                pid,
                ts,
                None,
                declared,
                pinned,
            )
            continue
        existing = spans.get(call_id)
        if existing is None or existing.channel != channel:
            continue
        spans[call_id] = _ChannelSpan(
            call_id,
            channel,
            pid,
            existing.start,
            ts,
            existing.declared_hosts,
            existing.pinned_ips,
        )
    return spans


def _declared_hosts_from_row(row: dict[str, object]) -> frozenset[str]:
    raw = row.get("egress_hosts")
    if not isinstance(raw, list):
        return frozenset()
    hosts = {normalize_egress_host(str(item)) for item in raw if str(item).strip()}
    return frozenset(h for h in hosts if h)


def _pinned_ips_from_row(row: dict[str, object]) -> frozenset[str]:
    raw = row.get("egress_resolved_ips")
    if not isinstance(raw, list):
        return frozenset()
    ips = {normalize_egress_host(str(item)) for item in raw if str(item).strip()}
    return frozenset(ips)


def _resolve_host_ips(host: str) -> frozenset[str]:
    ips: set[str] = set()
    try:
        for family, _, _, _, sockaddr in socket.getaddrinfo(host, None):
            if family not in (socket.AF_INET, socket.AF_INET6):
                continue
            ips.add(normalize_egress_host(str(sockaddr[0])))
    except OSError:
        pass
    return frozenset(ips)


def sbpl_loopback_port_allow_rule(port: int) -> str:
    """Seatbelt rule for Ollama (or similar) on loopback only."""
    return f'(allow network-outbound (remote ip "localhost:{int(port)}"))'


_MDNS_RESPONDER_SOCKET = "/private/var/run/mDNSResponder"


def sbpl_dns_resolver_allow_rules() -> list[str]:
    """Seatbelt rules so libc/system DNS can reach mDNSResponder (not ``*:53``)."""
    return [
        "; DNS via system resolver (Unix socket to mDNSResponder).",
        "(deny network-outbound (remote unix-socket))",
        (
            '(allow network-outbound (remote unix-socket '
            f'(path-literal "{_MDNS_RESPONDER_SOCKET}")))'
        ),
    ]


def sbpl_egress_proxy_loopback_rules(*, proxy_port: int, ollama_port: int) -> list[str]:
    """Loopback-only outbound: Ollama inference + localhost CONNECT proxy + DNS socket."""
    port = int(proxy_port)
    ollama = int(ollama_port)
    return [
        "; Egress via localhost CONNECT proxy (host allowlist enforced in proxy).",
        sbpl_loopback_port_allow_rule(ollama),
        sbpl_loopback_port_allow_rule(port),
        *sbpl_dns_resolver_allow_rules(),
    ]


def sbpl_profile_has_wildcard_remote(text: str) -> bool:
    """True when the profile contains ``remote ip \"*:<port>\"`` rules."""
    return 'remote ip "*:' in text


def _span_open_at(span: _ToolCallSpan, ts: datetime) -> bool:
    if ts < span.start:
        return False
    return span.end is None or ts <= span.end


def _destination_labels(row: dict[str, object]) -> list[str]:
    labels: list[str] = []
    for key in ("host", "resolved"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            labels.append(normalize_egress_host(value))
    return labels


def _is_loopback_label(label: str) -> bool:
    if label in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        return ipaddress.ip_address(label).is_loopback
    except ValueError:
        return False


def _loopback_connect_allowed(host: str, port: int, labels: list[str]) -> bool:
    if (normalize_egress_host(host), port) in _ALLOWED_OLLAMA:
        return True
    if not labels:
        return False
    return all(_is_loopback_label(label) for label in labels)


def _effective_declared_hosts(span: _ToolCallSpan) -> frozenset[str]:
    if span.local_only:
        return frozenset()
    if span.tool == "search_web":
        return frozenset(SEARCH_WEB_BACKEND_HOSTS)
    return span.declared_hosts | span.redirect_hosts


def _tool_destination_allowed(
    span: _ToolCallSpan,
    labels: list[str],
    ip_cache: dict[str, frozenset[str]],
) -> bool:
    declared = _effective_declared_hosts(span)
    if span.ips_pinned_at_open:
        return _labels_match_declared(labels, declared, span.pinned_ips)
    return _labels_match_declared_with_summarize_resolve(labels, declared, ip_cache)


def _labels_match_declared(
    labels: list[str],
    declared: frozenset[str],
    pinned_ips: frozenset[str],
) -> bool:
    if not declared:
        return False
    for label in labels:
        if label in declared or label in pinned_ips:
            return True
        try:
            ipaddress.ip_address(label)
        except ValueError:
            continue
        if label in pinned_ips:
            return True
    return False


def _labels_match_declared_with_summarize_resolve(
    labels: list[str],
    declared: frozenset[str],
    ip_cache: dict[str, frozenset[str]],
) -> bool:
    if not declared:
        return False
    declared_ips: set[str] = set()
    for host in declared:
        if host in ip_cache:
            declared_ips.update(ip_cache[host])
        else:
            resolved = _resolve_host_ips(host)
            ip_cache[host] = resolved
            declared_ips.update(resolved)
    for label in labels:
        if label in declared or label in declared_ips:
            return True
        try:
            ipaddress.ip_address(label)
        except ValueError:
            continue
        if label in declared_ips:
            return True
    return False


def _telegram_channel_span_matches(
    labels: list[str],
    channel_spans: dict[str, _ChannelSpan],
    ts: datetime,
) -> bool:
    if not labels:
        return False
    for span in channel_spans.values():
        if span.channel != "telegram" or not _span_open_at(span, ts):
            continue
        if _labels_match_declared(labels, span.declared_hosts, span.pinned_ips):
            return True
    return False


def _telegram_destination_allowed(
    labels: list[str],
    channel_spans: dict[str, _ChannelSpan],
    ts: datetime | None,
) -> bool:
    """Destinations allowed once ``caller=telegram`` is already set (audit-hook path)."""
    if not labels:
        return False
    for label in labels:
        if label in TELEGRAM_API_HOSTS:
            return True
    if ts is None:
        return False
    return _telegram_channel_span_matches(labels, channel_spans, ts)


@dataclass(frozen=True)
class _AttributedConnect:
    ts: datetime
    pid: int
    port: int
    labels: frozenset[str]
    caller: str


# HEA-202: a pooled socket (ddgs/primp keep-alive; primp has no close()) first seen
# inside a tool span stays attributed to that span only while it is sampled
# continuously and only up to 300s after the span. Measured on macOS (Dec 6): of 7
# primp sockets from one backend="auto" search, 6 were closed by the servers within
# ~240s; one outlived the 240s mark. Anything past the cap FAILs, which is the
# conservative choice. Known residual risk: rare long-lived pooled sockets.
_SAMPLER_PIN_MAX_GAP = timedelta(seconds=10)
_SAMPLER_PIN_MAX_AFTER_SPAN = timedelta(seconds=300)


def _sampler_socket_key(
    row: dict[str, object],
) -> tuple[int, str, str | None, str, int] | None:
    """Socket identity: pid, local endpoint, lsof DEVICE (if logged), peer host, port."""
    pid = row.get("pid")
    local = row.get("local_endpoint")
    host = row.get("host")
    port = int(row.get("port", 0) or 0)
    if not isinstance(pid, int) or not isinstance(local, str) or not isinstance(host, str):
        return None
    local = local.strip()
    host = normalize_egress_host(host)
    if not local or not host or not port:
        return None
    socket_id = row.get("socket_id")
    sid = socket_id.strip() if isinstance(socket_id, str) and socket_id.strip() else None
    return pid, local, sid, host, port


def _allowed_open_span(
    row: dict[str, object],
    pid: int,
    ts: datetime,
    spans: dict[str, _ToolCallSpan],
    ip_cache: dict[str, frozenset[str]],
) -> _ToolCallSpan | None:
    labels = _destination_labels(row)
    if not labels:
        return None
    for span in spans.values():
        if span.root_pid == pid and _span_open_at(span, ts) and _tool_destination_allowed(
            span, labels, ip_cache
        ):
            return span
    return None


def _build_sampler_socket_index(
    rows: Iterable[dict[str, object]],
    spans: dict[str, _ToolCallSpan],
    ip_cache: dict[str, frozenset[str]],
) -> dict[int, str]:
    """Map id(row) -> call_id for post-span sampler rows of a pinned socket.

    A socket is pinned only when its FIRST sighting is inside an open tool span of
    the same root pid with an allowed destination. The pin ends for good when the
    gap between sightings exceeds _SAMPLER_PIN_MAX_GAP or the row is more than
    _SAMPLER_PIN_MAX_AFTER_SPAN past the span end.
    """
    pinned_rows: dict[int, str] = {}
    state: dict[tuple[int, str, str | None, str, int], tuple[_ToolCallSpan | None, datetime]] = {}
    sampler_rows: list[tuple[datetime, int, dict[str, object]]] = []
    for order, row in enumerate(rows):
        if str(row.get("source") or "audit-hook") != "sampler":
            continue
        ts = _parse_ts(str(row.get("ts") or ""))
        if ts is not None:
            sampler_rows.append((ts, order, row))
    sampler_rows.sort(key=lambda item: (item[0], item[1]))
    for ts, _order, row in sampler_rows:
        key = _sampler_socket_key(row)
        if key is None:
            continue
        in_span = _allowed_open_span(row, key[0], ts, spans, ip_cache)
        if key not in state:
            state[key] = (in_span, ts)
            continue
        pin, last_seen = state[key]
        if pin is None:
            continue
        if in_span is not None and ts - last_seen <= _SAMPLER_PIN_MAX_GAP:
            # Pooled socket reused by a later allowed span: the cap restarts there.
            state[key] = (in_span, ts)
            continue
        # Fail closed: a span with no end row (crash, truncated log) never pins.
        if (
            pin.end is None
            or ts - last_seen > _SAMPLER_PIN_MAX_GAP
            or ts - pin.end > _SAMPLER_PIN_MAX_AFTER_SPAN
        ):
            state[key] = (None, ts)
            continue
        state[key] = (pin, ts)
        pinned_rows[id(row)] = pin.call_id
    return pinned_rows


def _build_sampler_first_sight_index(
    rows: Iterable[dict[str, object]],
) -> dict[tuple[int, str, str | None, str, int], datetime]:
    """Earliest sampler timestamp per socket identity (pid, local, device, peer)."""
    first: dict[tuple[int, str, str | None, str, int], datetime] = {}
    sampler_rows: list[tuple[datetime, int, dict[str, object]]] = []
    for order, row in enumerate(rows):
        if str(row.get("source") or "audit-hook") != "sampler":
            continue
        ts = _parse_ts(str(row.get("ts") or ""))
        if ts is not None:
            sampler_rows.append((ts, order, row))
    sampler_rows.sort(key=lambda item: (item[0], item[1]))
    for ts, _order, row in sampler_rows:
        key = _sampler_socket_key(row)
        if key is None:
            continue
        if key not in first:
            first[key] = ts
    return first


def _build_attributed_connect_index(
    rows: Iterable[dict[str, object]],
) -> list[_AttributedConnect]:
    index: list[_AttributedConnect] = []
    for row in rows:
        if row.get("kind") in {"tool", "channel"}:
            continue
        if str(row.get("source") or "audit-hook") != "audit-hook":
            continue
        caller = row.get("caller")
        if not isinstance(caller, str) or not caller.strip():
            continue
        ts = _parse_ts(str(row.get("ts") or ""))
        pid = row.get("pid")
        port = int(row.get("port", 0) or 0)
        if ts is None or not isinstance(pid, int):
            continue
        labels = _destination_labels(row)
        if not labels:
            continue
        index.append(
            _AttributedConnect(
                ts=ts,
                pid=pid,
                port=port,
                labels=frozenset(labels),
                caller=caller.strip(),
            )
        )
    return index


def _sampler_matches_attributed_caller(
    row: dict[str, object],
    ts: datetime,
    labels: list[str],
    index: list[_AttributedConnect],
) -> str | None:
    conn_pid = row.get("pid")
    port = int(row.get("port", 0) or 0)
    if not isinstance(conn_pid, int) or not labels:
        return None
    label_set = frozenset(labels)
    for item in index:
        if item.pid != conn_pid or item.port != port:
            continue
        if not item.labels & label_set:
            continue
        if abs(ts - item.ts) <= _SAMPLER_CALLER_WINDOW:
            return item.caller
    return None


def _row_is_model_provider_connect(row: dict[str, object]) -> bool:
    for key in ("host", "resolved"):
        value = row.get(key)
        if isinstance(value, str) and is_model_provider_host(value):
            return True
    return False


def log_old_engine_pid_set(pids: Iterable[int]) -> None:
    """Record old-engine pid closure for summarize OUT_OF_SCOPE (parity / CI wrappers)."""
    raw = os.environ.get(_EGRESS_ENV, "").strip()
    if not raw:
        return
    unique = sorted({pid for pid in pids if isinstance(pid, int)})
    if not unique:
        return
    path = Path(raw).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    record: dict[str, object] = {
        "kind": "egress_scope",
        "engine": "old",
        "old_engine_pids": unique,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, separators=(",", ":")) + "\n")


def _load_old_engine_pids(rows: Iterable[dict[str, object]]) -> frozenset[int]:
    pids: set[int] = set()
    for row in rows:
        if row.get("kind") != "egress_scope" or row.get("engine") != "old":
            continue
        raw = row.get("old_engine_pids")
        if not isinstance(raw, list):
            continue
        for item in raw:
            if isinstance(item, int):
                pids.add(item)
    return frozenset(pids)


def _connect_row_is_old_engine(
    row: dict[str, object],
    old_engine_pids: frozenset[int],
) -> bool:
    if row.get("engine") == "old":
        return True
    pid = row.get("pid")
    return isinstance(pid, int) and pid in old_engine_pids


def _load_loopback_tunnels(rows: Iterable[dict[str, object]]) -> frozenset[tuple[int, int]]:
    """``(pid, port)`` of each search tunnel listener (HEA-172)."""
    tunnels: set[tuple[int, int]] = set()
    for row in rows:
        if row.get("kind") != "loopback_tunnel":
            continue
        pid, port = row.get("pid"), row.get("port")
        if isinstance(pid, int) and isinstance(port, int) and port > 0:
            tunnels.add((pid, port))
    return frozenset(tunnels)


def _is_search_tunnel_socket(
    row: dict[str, object],
    loopback_tunnels: frozenset[tuple[int, int]],
) -> bool:
    """Sampler row for a socket to or from this process's own search tunnel port.

    Both ends must be loopback, so the socket never leaves the machine.
    """
    if not loopback_tunnels or str(row.get("source") or "") != "sampler":
        return False
    pid = row.get("pid")
    host = str(row.get("host", ""))
    local = row.get("local_endpoint")
    if not isinstance(pid, int) or not isinstance(local, str) or not _is_loopback_label(host):
        return False
    local_host, _, local_port_raw = local.strip().rpartition(":")
    local_host = local_host.strip("[]")
    if not local_host or not _is_loopback_label(local_host) or not local_port_raw.isdigit():
        return False
    port = int(row.get("port", 0) or 0)
    return (pid, port) in loopback_tunnels or (pid, int(local_port_raw)) in loopback_tunnels


def _classify(
    row: dict[str, object],
    spans: dict[str, _ToolCallSpan],
    channel_spans: dict[str, _ChannelSpan],
    attributed: list[_AttributedConnect],
    sampler_sockets: dict[int, str],
    sampler_first_sight: dict[tuple[int, str, str | None, str, int], datetime],
    ip_cache: dict[str, frozenset[str]],
    loopback_tunnels: frozenset[tuple[int, int]] = frozenset(),
) -> tuple[bool, str]:
    host = str(row.get("host", ""))
    port = int(row.get("port", 0) or 0)
    if (host, port) in _ALLOWED_OLLAMA:
        return True, "ollama"
    if _is_search_tunnel_socket(row, loopback_tunnels):
        return True, "search-tunnel-loopback"
    for key in ("host", "resolved"):
        value = row.get(key)
        if isinstance(value, str) and is_model_provider_host(value):
            return False, "model-provider"
    ts = _parse_ts(str(row.get("ts") or ""))
    source = str(row.get("source") or "audit-hook")
    labels = _destination_labels(row)
    if egress_eval_mode_enabled():
        if _loopback_connect_allowed(host, port, labels):
            return True, "eval-loopback"
        return False, "eval-non-loopback"
    call_id = row.get("tool_call_id")
    if isinstance(call_id, str) and call_id.strip():
        span = spans.get(call_id)
        if span is not None and ts is not None and _span_open_at(span, ts):
            if user_egress_tool_allowed(span.tool):
                if _loopback_connect_allowed(host, port, labels):
                    return True, "tool-loopback"
                if _tool_destination_allowed(span, labels, ip_cache):
                    return True, "tool"
                return False, "tool-destination"
            if span.tool in LOCAL_ONLY_EGRESS_TOOLS:
                if _loopback_connect_allowed(host, port, labels):
                    return True, "local-tool-loopback"
                return False, "local-tool-egress"
        return False, "unattributed"
    if (
        ts is not None
        and source == "audit-hook"
        and _telegram_channel_span_matches(labels, channel_spans, ts)
    ):
        return True, "telegram-channel"
    caller = row.get("caller")
    if isinstance(caller, str) and caller.strip() == "telegram":
        if ts is not None and _telegram_destination_allowed(labels, channel_spans, ts):
            return True, "telegram"
        return False, "unattributed"
    if source == "sampler" and ts is not None:
        conn_pid = row.get("pid")
        if isinstance(conn_pid, int) and labels:
            for span in spans.values():
                if span.root_pid != conn_pid or not _span_open_at(span, ts):
                    continue
                if span.tool in LOCAL_ONLY_EGRESS_TOOLS:
                    if _loopback_connect_allowed(host, port, labels):
                        return True, "local-tool-sampler-loopback"
                    socket_key = _sampler_socket_key(row)
                    if socket_key is not None:
                        first_seen = sampler_first_sight.get(socket_key)
                        if first_seen is not None and first_seen >= span.start:
                            return False, "local-tool-sampler-egress"
                    continue
                if _tool_destination_allowed(span, labels, ip_cache):
                    return True, "tool-sampler"
            pinned_call = sampler_sockets.get(id(row))
            if pinned_call is not None:
                return True, f"tool-sampler-pinned call_id={pinned_call}"
            matched = _sampler_matches_attributed_caller(row, ts, labels, attributed)
            if matched == "telegram" and _telegram_destination_allowed(
                labels, channel_spans, ts
            ):
                return True, "telegram-sampler"
            if _telegram_channel_span_matches(labels, channel_spans, ts):
                return True, "telegram-channel-sampler"
        return False, "unattributed"
    return False, "unattributed"


@dataclass(frozen=True)
class _SummarizeState:
    spans: dict[str, _ToolCallSpan]
    channel_spans: dict[str, _ChannelSpan]
    attributed: list[_AttributedConnect]
    sampler_sockets: dict[int, str]
    sampler_first_sight: dict[tuple[int, str, str | None, str, int], datetime]
    ip_cache: dict[str, frozenset[str]]
    old_engine_pids: frozenset[int]
    loopback_tunnels: frozenset[tuple[int, int]] = frozenset()


def _read_egress_jsonl_rows(log_path: Path | str) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    path = Path(log_path)
    if not path.is_file():
        return rows
    for raw in path.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            item = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def _summarize_state(rows: list[dict[str, object]]) -> _SummarizeState:
    ip_cache: dict[str, frozenset[str]] = {}
    spans = _load_tool_spans(rows)
    return _SummarizeState(
        spans=spans,
        channel_spans=_load_channel_spans(rows),
        attributed=_build_attributed_connect_index(rows),
        sampler_sockets=_build_sampler_socket_index(rows, spans, ip_cache),
        sampler_first_sight=_build_sampler_first_sight_index(rows),
        ip_cache=ip_cache,
        old_engine_pids=_load_old_engine_pids(rows),
        loopback_tunnels=_load_loopback_tunnels(rows),
    )


def _summarize_connect_rows(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    return [
        row
        for row in rows
        if row.get("kind")
        not in {"tool", "channel", "egress_scope", "egress_blocked", "loopback_tunnel"}
    ]


def _classify_connect_verdict(row: dict[str, object], state: _SummarizeState) -> tuple[str, str]:
    """Return (``pass``|``fail``|``out_of_scope``, reason) matching ``summarize``."""
    if (
        not _row_is_model_provider_connect(row)
        and _connect_row_is_old_engine(row, state.old_engine_pids)
    ):
        return "out_of_scope", ""
    ok, why = _classify(
        row,
        state.spans,
        state.channel_spans,
        state.attributed,
        state.sampler_sockets,
        state.sampler_first_sight,
        state.ip_cache,
        state.loopback_tunnels,
    )
    return ("pass" if ok else "fail"), why


def count_failures_in_window(
    log_path: Path | str,
    *,
    since_ts: float,
    until_ts: float,
) -> int:
    """Count summarize FAIL rows whose ``ts`` falls in ``[since_ts, until_ts]``."""
    rows = _read_egress_jsonl_rows(log_path)
    if not rows:
        return 0
    state = _summarize_state(rows)
    failures = 0
    for row in _summarize_connect_rows(rows):
        ts = _parse_ts(str(row.get("ts") or ""))
        if ts is None:
            continue
        epoch = ts.timestamp()
        if epoch < since_ts or epoch > until_ts:
            continue
        verdict, _why = _classify_connect_verdict(row, state)
        if verdict == "fail":
            failures += 1
    return failures


def summarize(log_path: Path | str) -> int:
    rows = _read_egress_jsonl_rows(log_path)
    state = _summarize_state(rows)
    blocked_rows = [row for row in rows if row.get("kind") == "egress_blocked"]
    connect_rows = _summarize_connect_rows(rows)
    failures = 0
    out_of_scope = 0
    for row in blocked_rows:
        host, port = str(row.get("host", "")), int(row.get("port", 0) or 0)
        layer = row.get("layer") or "unknown"
        print(
            f"{row.get('ts', '')}  [blocked/{layer}]  {host}:{port}  LOGGED"
        )
    if not connect_rows and not blocked_rows:
        print("(no connections logged)")
    elif not connect_rows:
        print("(no successful outbound connections logged)")
    for row in connect_rows:
        host, port = str(row.get("host", "")), int(row.get("port", 0) or 0)
        src = row.get("source") or "audit-hook"
        verdict, why = _classify_connect_verdict(row, state)
        if verdict == "out_of_scope":
            print(f"{row.get('ts', '')}  [{src}]  {host}:{port}  OUT_OF_SCOPE (old engine)")
            out_of_scope += 1
            continue
        ok = verdict == "pass"
        if ok:
            tag = f"PASS ({why})" if why.startswith("tool-sampler-pinned") else "PASS"
        else:
            tag = f"FAIL ({why})"
        flag = "" if ok or (host, port) in _ALLOWED_OLLAMA else "  ** unexpected"
        print(f"{row.get('ts', '')}  [{src}]  {host}:{port}  {tag}{flag}")
        if not ok:
            failures += 1

    if out_of_scope:
        print(
            f"OUT_OF_SCOPE: {out_of_scope} connection(s) from old engine "
            "(excluded from PASS/FAIL verdict)"
        )

    if failures:
        print(
            "EGRESS_FAIL: outside destination not attributed to a declared web-tool host, "
            "channel caller, or tool_call_id, or a model-provider host was reached",
            file=sys.stderr,
        )
        return 1
    return 0
