"""Egress summarize policy and tool markers for hearth-nb (HEA-158/163/161/164; stdlib only).

Declared egress hostnames are resolved with ``socket.getaddrinfo`` when a tool
span opens; summarize matches sampler rows against that call-time IP set (and the
hostnames), not a fresh DNS lookup.
"""

from __future__ import annotations

import asyncio
import contextvars
import ipaddress
import json
import os
import secrets
import socket
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, TypeVar

from hearth_nb.egress_hosts import normalize_egress_host

_T = TypeVar("_T")

USER_EGRESS_TOOLS = frozenset({"search_web", "research_web_page"})
_EGRESS_ENV = "HEARTH_EGRESS_LOG"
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


def current_tool_call_id() -> str | None:
    return _TOOL_CALL_ID.get()


@dataclass(frozen=True)
class _ToolCallSpan:
    call_id: str
    tool: str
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
) -> None:
    if phase not in {"start", "end"} or tool not in USER_EGRESS_TOOLS:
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
    call_id = secrets.token_hex(8)
    log_tool_phase("start", tool, call_id=call_id, egress_hosts=declared_hosts)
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
            phase not in {"start", "end"}
            or not isinstance(tool, str)
            or not isinstance(call_id, str)
            or not isinstance(pid, int)
            or tool not in USER_EGRESS_TOOLS
            or ts is None
        ):
            continue
        if phase == "start":
            declared = _declared_hosts_from_row(row)
            pinned = _pinned_ips_from_row(row)
            spans[call_id] = _ToolCallSpan(call_id, tool, pid, ts, None, declared, pinned)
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


def _classify(
    row: dict[str, object],
    spans: dict[str, _ToolCallSpan],
) -> tuple[bool, str]:
    host = str(row.get("host", ""))
    port = int(row.get("port", 0) or 0)
    if (host, port) in _ALLOWED_OLLAMA:
        return True, "ollama"
    for key in ("host", "resolved"):
        value = row.get(key)
        if isinstance(value, str) and is_model_provider_host(value):
            return False, "model-provider"
    ts = _parse_ts(str(row.get("ts") or ""))
    source = str(row.get("source") or "audit-hook")
    call_id = row.get("tool_call_id")
    if isinstance(call_id, str) and call_id.strip():
        span = spans.get(call_id)
        if (
            span is not None
            and span.tool in USER_EGRESS_TOOLS
            and ts is not None
            and _span_open_at(span, ts)
        ):
            return True, "tool"
        return False, "unattributed"
    if source != "sampler" or ts is None:
        return False, "unattributed"
    conn_pid = row.get("pid")
    if not isinstance(conn_pid, int):
        return False, "unattributed"
    labels = _destination_labels(row)
    if not labels:
        return False, "unattributed"
    for span in spans.values():
        if span.root_pid != conn_pid or not _span_open_at(span, ts):
            continue
        if _labels_match_declared(labels, span.declared_hosts, span.pinned_ips):
            return True, "tool-sampler"
    return False, "unattributed"


def summarize(log_path: Path | str) -> int:
    rows: list[dict[str, object]] = []
    path = Path(log_path)
    if path.is_file():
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

    spans = _load_tool_spans(rows)
    connect_rows = [row for row in rows if row.get("kind") != "tool"]
    failures = 0
    if not connect_rows:
        print("(no connections logged)")
    for row in connect_rows:
        ok, why = _classify(row, spans)
        host, port = str(row.get("host", "")), int(row.get("port", 0) or 0)
        src = row.get("source") or "audit-hook"
        tag = "PASS" if ok else f"FAIL ({why})"
        flag = "" if ok or (host, port) in _ALLOWED_OLLAMA else "  ** unexpected"
        print(f"{row.get('ts', '')}  [{src}]  {host}:{port}  {tag}{flag}")
        if not ok:
            failures += 1

    if failures:
        print(
            "EGRESS_FAIL: outside destination not attributed to a declared web-tool host "
            "or tool_call_id, or a model-provider host was reached",
            file=sys.stderr,
        )
        return 1
    return 0