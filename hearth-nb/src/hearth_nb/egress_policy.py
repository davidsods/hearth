"""Egress summarize policy and tool markers for hearth-nb (HEA-158/163; stdlib only)."""

from __future__ import annotations

import contextvars
import json
import os
import secrets
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable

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


def log_tool_phase(
    phase: str,
    tool: str,
    *,
    call_id: str,
    pid: int | None = None,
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
    record = {
        "kind": "tool",
        "phase": phase,
        "tool": tool,
        "tool_call_id": call_id,
        "pid": os.getpid() if pid is None else pid,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, separators=(",", ":")) + "\n")


@contextmanager
def user_egress_tool(tool: str) -> Iterator[None]:
    call_id = secrets.token_hex(8)
    log_tool_phase("start", tool, call_id=call_id)
    token = _TOOL_CALL_ID.set(call_id)
    try:
        yield
    finally:
        _TOOL_CALL_ID.reset(token)
        log_tool_phase("end", tool, call_id=call_id)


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
            spans[call_id] = _ToolCallSpan(call_id, tool, pid, ts, None)
            continue
        existing = spans.get(call_id)
        if existing is None or existing.tool != tool:
            continue
        spans[call_id] = _ToolCallSpan(call_id, tool, pid, existing.start, ts)
    return spans


def _classify(row: dict[str, object], spans: dict[str, _ToolCallSpan]) -> tuple[bool, str]:
    host = str(row.get("host", ""))
    port = int(row.get("port", 0) or 0)
    if (host, port) in _ALLOWED_OLLAMA:
        return True, "ollama"
    for key in ("host", "resolved"):
        value = row.get(key)
        if isinstance(value, str) and is_model_provider_host(value):
            return False, "model-provider"
    call_id = row.get("tool_call_id")
    if not isinstance(call_id, str) or not call_id.strip():
        return False, "unattributed"
    span = spans.get(call_id)
    if span is None or span.tool not in USER_EGRESS_TOOLS:
        return False, "unattributed"
    ts = _parse_ts(str(row.get("ts") or ""))
    if ts is None:
        return False, "unattributed"
    if ts < span.start or (span.end is not None and ts > span.end):
        return False, "unattributed"
    return True, "tool"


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
            "EGRESS_FAIL: outside destination missing tool_call_id for an allowed tool, "
            "or a model-provider host was reached",
            file=sys.stderr,
        )
        return 1
    return 0