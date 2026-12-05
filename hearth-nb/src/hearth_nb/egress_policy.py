"""Egress summarize policy and tool markers for hearth-nb (HEA-158; stdlib only)."""

from __future__ import annotations

import json
import os
import subprocess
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


@dataclass(frozen=True)
class _ToolInterval:
    tool: str
    root_pid: int
    start: datetime
    end: datetime | None


def log_tool_phase(phase: str, tool: str, *, pid: int | None = None) -> None:
    if phase not in {"start", "end"} or tool not in USER_EGRESS_TOOLS:
        raise ValueError(f"bad tool phase {phase!r} / {tool!r}")
    raw = os.environ.get(_EGRESS_ENV, "").strip()
    if not raw:
        return
    path = Path(raw).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "kind": "tool",
        "phase": phase,
        "tool": tool,
        "pid": os.getpid() if pid is None else pid,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, separators=(",", ":")) + "\n")


@contextmanager
def user_egress_tool(tool: str) -> Iterator[None]:
    log_tool_phase("start", tool)
    try:
        yield
    finally:
        log_tool_phase("end", tool)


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


def _child_pids(parent: int) -> list[int]:
    proc_children = Path(f"/proc/{parent}/task/{parent}/children")
    if proc_children.is_file():
        try:
            text = proc_children.read_text(encoding="utf-8").strip()
        except OSError:
            return []
        return [int(p) for p in text.split() if p.isdigit()]
    try:
        out = subprocess.run(
            ["pgrep", "-P", str(parent)],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    return [int(line) for line in out.stdout.splitlines() if line.strip().isdigit()]


def _pid_tree(root: int) -> set[int]:
    pending, seen = [root], set()
    while pending:
        pid = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        pending.extend(p for p in _child_pids(pid) if p not in seen)
    return seen


_tree_cache: dict[int, set[int]] = {}


def _tree_for(root_pid: int) -> set[int]:
    if root_pid not in _tree_cache:
        _tree_cache[root_pid] = _pid_tree(root_pid)
    return _tree_cache[root_pid]


def _load_tool_intervals(rows: Iterable[dict[str, object]]) -> list[_ToolInterval]:
    stacks: dict[int, list[tuple[str, datetime]]] = {}
    intervals: list[_ToolInterval] = []
    for row in rows:
        if row.get("kind") != "tool":
            continue
        phase, tool, pid = row.get("phase"), row.get("tool"), row.get("pid")
        ts = _parse_ts(str(row.get("ts") or ""))
        if (
            phase not in {"start", "end"}
            or not isinstance(tool, str)
            or not isinstance(pid, int)
            or tool not in USER_EGRESS_TOOLS
            or ts is None
        ):
            continue
        if phase == "start":
            stacks.setdefault(pid, []).append((tool, ts))
            continue
        if not stacks.get(pid):
            continue
        started_tool, start_ts = stacks[pid].pop()
        if started_tool != tool:
            stacks[pid].append((started_tool, start_ts))
            continue
        intervals.append(_ToolInterval(tool, pid, start_ts, ts))
    for pid, pending in stacks.items():
        for tool, start_ts in pending:
            intervals.append(_ToolInterval(tool, pid, start_ts, None))
    return intervals


def _active_tools(intervals: list[_ToolInterval], ts: datetime, pid: int) -> set[str]:
    active: set[str] = set()
    for interval in intervals:
        if ts < interval.start or (interval.end is not None and ts > interval.end):
            continue
        if pid in _tree_for(interval.root_pid):
            active.add(interval.tool)
    return active


def _classify(row: dict[str, object], intervals: list[_ToolInterval]) -> tuple[bool, str]:
    host = str(row.get("host", ""))
    port = int(row.get("port", 0) or 0)
    if (host, port) in _ALLOWED_OLLAMA:
        return True, "ollama"
    for key in ("host", "resolved"):
        value = row.get(key)
        if isinstance(value, str) and is_model_provider_host(value):
            return False, "model-provider"
    ts = _parse_ts(str(row.get("ts") or ""))
    conn_pid = row.get("pid")
    if ts is None or not isinstance(conn_pid, int):
        return False, "unattributed"
    if _active_tools(intervals, ts, conn_pid) & USER_EGRESS_TOOLS:
        return True, "tool"
    return False, "unattributed"


def summarize(log_path: Path | str) -> int:
    _tree_cache.clear()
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

    intervals = _load_tool_intervals(rows)
    connect_rows = [row for row in rows if row.get("kind") != "tool"]
    failures = 0
    if not connect_rows:
        print("(no connections logged)")
    for row in connect_rows:
        ok, why = _classify(row, intervals)
        host, port = str(row.get("host", "")), int(row.get("port", 0) or 0)
        src = row.get("source") or "audit-hook"
        tag = "PASS" if ok else f"FAIL ({why})"
        flag = "" if ok or (host, port) in _ALLOWED_OLLAMA else "  ** unexpected"
        print(f"{row.get('ts', '')}  [{src}]  {host}:{port}  {tag}{flag}")
        if not ok:
            failures += 1

    if failures:
        print(
            "EGRESS_FAIL: outside destination not attributed to search_web or "
            "research_web_page, or a model-provider host was reached",
            file=sys.stderr,
        )
        return 1
    return 0