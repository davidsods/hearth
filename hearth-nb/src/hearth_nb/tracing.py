"""Local-only per-turn tracing (HEA-77).

Every inbound turn gets one trace: the user message, routed intent, tools offered, each
model call (model, num_ctx, latency, token counts), each tool call (arguments, result or
error), retries, and the final reply. Model and tool spans come from PydanticAI's built-in
OpenTelemetry instrumentation (``pydantic_ai.capabilities.Instrumentation``) wired to a
private ``TracerProvider`` whose only processor is :class:`LocalSqliteSpanExporter`.

Privacy guarantees:

* Nothing leaves the Mac. The provider is never installed globally, has no OTLP/Logfire
  exporter, and ignores ``OTEL_EXPORTER_OTLP_*`` / ``LOGFIRE_*`` env vars.
* Every stored string goes through :func:`hearth_nb.secret_redaction.redact_secrets`
  plus exact-value redaction of configured secrets and chat ids.
* Retention is capped (``HEARTH_TRACING_MAX_TURNS`` turns and ``HEARTH_TRACING_MAX_MB``).
* ``HEARTH_TRACING=0`` turns it off. Tracing errors never break a turn.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path
from typing import Any

from nanobot.providers.base import ToolCallRequest

from hearth_nb.mail import MAIL_READ_TOOL_NAMES
from hearth_nb.secret_redaction import redact_secrets, register_exact_secret

logger = logging.getLogger(__name__)

TRACES_DB_NAME = "traces.db"
DEFAULT_MAX_TURNS = 500
DEFAULT_MAX_MB = 50
MAX_ATTR_CHARS = 6000
MAX_MESSAGE_CHARS = 4000

ROOT_SPAN_NAME = "hearth.turn"
_REDACTED_FILL = "[REDACTED]"
_RECENT_TRACE_LIMIT = 128
_CLIPPED = re.compile(r"…(?:\[(?:\+)?\d+ chars\]| \[truncated\])")
_FILL_NAME = re.compile(r"browser(?:_|\\+u005[fF])fill")

# Attributes that only duplicate other data (or are Logfire UI hints) — never stored.
_DROP_ATTRS = frozenset(
    {
        "logfire.json_schema",
        "logfire.msg",
        "gen_ai.tool.definitions",
        "pydantic_ai.all_messages",
        "gen_ai.agent.call.id",
        "gen_ai.conversation.id",
    }
)

_CURRENT_TURN: contextvars.ContextVar["TurnTrace | None"] = contextvars.ContextVar(
    "hearth_current_turn", default=None
)


# --------------------------------------------------------------------------- redaction


class Redactor:
    """Pattern redaction (shared with logs) + exact-value redaction of known secrets."""

    def __init__(self, secrets: Sequence[str] = (), chat_ids: Sequence[str] = ()) -> None:
        self._secrets = sorted(
            {s for s in (str(x).strip() for x in secrets) if len(s) >= 6},
            key=len,
            reverse=True,
        )
        self._chat_ids = sorted(
            {c for c in (str(x).strip().lstrip("-") for x in chat_ids) if len(c) >= 5},
            key=len,
            reverse=True,
        )
        for secret in self._secrets:
            register_exact_secret(secret)

    def add_secret(self, secret: str) -> None:
        """Exact-match redaction for a runtime secret (for example a bot token)."""
        cleaned = str(secret).strip()
        if len(cleaned) < 6 or cleaned in self._secrets:
            return
        self._secrets.append(cleaned)
        self._secrets.sort(key=len, reverse=True)
        register_exact_secret(cleaned)

    def add_chat_id(self, chat_id: str) -> None:
        digits = "".join(ch for ch in str(chat_id) if ch.isdigit())
        if len(digits) >= 5 and digits not in self._chat_ids:
            self._chat_ids.append(digits)
            self._chat_ids.sort(key=len, reverse=True)

    def _leaves(self, value: Any) -> Any:
        if isinstance(value, str):
            for secret in self._secrets:
                value = value.replace(secret, "<REDACTED>")
            return redact_secrets(value)
        if isinstance(value, dict):
            return {k: self._leaves(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._leaves(v) for v in value]
        return value

    def text(self, value: Any, limit: int = MAX_ATTR_CHARS) -> str:
        # Redact raw strings before JSON escaping can split a secret.
        s = value if isinstance(value, str) else _to_json(self._leaves(value))
        for secret in self._secrets:
            if secret in s:
                s = s.replace(secret, "<REDACTED>")
        s = redact_secrets(s)
        for cid in self._chat_ids:
            if cid in s:
                s = s.replace(cid, "<CHAT_ID>")
        return truncate(s, limit)


def register_live_secret_redaction(secret: str) -> None:
    """Register a runtime secret for exact redaction in logs and every trace store."""
    cleaned = str(secret).strip()
    if len(cleaned) < 6:
        return
    register_exact_secret(cleaned)
    turn = current_turn()
    if turn is not None and turn.runtime is not None:
        turn.runtime.redactor.add_secret(cleaned)
    with _RUNTIMES_LOCK:
        for runtime in _RUNTIMES.values():
            runtime.redactor.add_secret(cleaned)


def truncate(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    return text[: max(0, limit - 20)] + f"…[+{len(text) - limit + 20} chars]"


def _to_json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except Exception:  # pragma: no cover - defensive
        return str(value)


def chat_ref(chat_id: str) -> str:
    """Stable, non-reversible reference for a chat (never store the raw id)."""
    raw = str(chat_id)
    channel = raw.split(":", 1)[0] if ":" in raw else "chat"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    return f"{channel}:{digest}"


# --------------------------------------------------------------------------- storage


_SCHEMA = """
CREATE TABLE IF NOT EXISTS turns (
    trace_id TEXT PRIMARY KEY,
    started_at REAL NOT NULL,
    ended_at REAL,
    duration_ms REAL,
    source TEXT,
    channel TEXT,
    chat_ref TEXT,
    user_message TEXT,
    intent TEXT,
    tool_profile TEXT,
    tools_offered TEXT,
    tools_invoked TEXT,
    model TEXT,
    num_ctx INTEGER,
    final_reply TEXT,
    status TEXT,
    error TEXT,
    retries INTEGER DEFAULT 0,
    label TEXT
);
CREATE INDEX IF NOT EXISTS turns_started ON turns(started_at);
CREATE TABLE IF NOT EXISTS spans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id TEXT NOT NULL,
    span_id TEXT,
    parent_span_id TEXT,
    name TEXT,
    kind TEXT,
    started_at REAL,
    duration_ms REAL,
    status TEXT,
    error TEXT,
    attrs TEXT
);
CREATE INDEX IF NOT EXISTS spans_trace ON spans(trace_id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id TEXT NOT NULL,
    ts REAL,
    name TEXT,
    attrs TEXT
);
CREATE INDEX IF NOT EXISTS events_trace ON events(trace_id);
"""


class TraceStore:
    """Small SQLite store for turn traces (separate file next to hearth.db)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._active: dict[str, TurnTrace] = {}
        self._recent: OrderedDict[str, TurnTrace] = OrderedDict()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            with contextlib.suppress(sqlite3.DatabaseError):
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA secure_delete=ON")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()
        with contextlib.suppress(OSError):
            os.chmod(self.path, 0o600)

    def close(self) -> None:
        with self._lock:
            with contextlib.suppress(Exception):
                self._conn.close()

    # writes ---------------------------------------------------------------
    def begin_turn(self, turn: TurnTrace) -> None:
        with self._lock:
            turn._store = self
            self._active[turn.trace_id] = turn

    def _turn_for_write(self, trace_id: str) -> TurnTrace | None:
        if trace_id in self._recent:
            self._recent.move_to_end(trace_id)
        return self._active.get(trace_id) or self._recent.get(trace_id)

    def finish_turn(self, turn: TurnTrace) -> None:
        with self._lock:
            try:
                self.upsert_turn(turn.to_row())
            finally:
                self._active.pop(turn.trace_id, None)
                self._recent[turn.trace_id] = TurnTrace(
                    turn.trace_id, turn.runtime, _fills=turn._fills, _store=self,
                )
                if len(self._recent) > _RECENT_TRACE_LIMIT:
                    self._recent.popitem(last=False)
                self._scrub_fill_rows(turn)

    def register_fill(self, turn: TurnTrace, value: str) -> None:
        with self._lock:
            if turn._add_fill(value) and self._turn_for_write(turn.trace_id) is not None:
                try:
                    self._scrub_fill_rows(turn)
                except sqlite3.Error:
                    logger.debug("trace fill scrub failed", exc_info=True)

    def _scrub_fill_rows(self, turn: TurnTrace) -> None:
        if not turn._fills:
            return
        with self._conn:
            for table in ("spans", "events", "turns"):
                rows = self._conn.execute(
                    f"SELECT rowid AS rid, * FROM {table} WHERE trace_id=?", (turn.trace_id,),
                )
                for record in rows.fetchall():
                    row = dict(record)
                    json_fields = {"attrs", "tools_offered", "tools_invoked"} & row.keys()
                    for key in json_fields:
                        row[key] = _loads(row[key], row[key])
                    clean = turn.redact_browser_fill_row(row)
                    updates = {
                        k: _to_json(v) if k in json_fields else v
                        for k, v in clean.items() if v != row[k]
                    }
                    if updates:
                        assignments = ",".join(f"{key}=?" for key in updates)
                        self._conn.execute(
                            f"UPDATE {table} SET {assignments} WHERE rowid=?",
                            (*updates.values(), row["rid"]),
                        )
        # Secure deletion clears replaced payloads in pages. Truncate old WAL frames too.
        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()

    def _redact_write(self, row: dict[str, Any]) -> dict[str, Any] | None:
        turn = self._turn_for_write(row["trace_id"])
        if turn is None:
            # An evicted or foreign trace has no known redaction policy.
            return None
        attrs = row.get("attrs") or {}
        for key in ("input_messages", "output_messages"):
            turn.note_browser_fill_messages(attrs.get(key))
        if _is_browser_fill(attrs.get("tool")) and "arguments" in attrs:
            turn.note_browser_fill(attrs["arguments"])
            row = {**row, "attrs": {**attrs, "arguments": _REDACTED_FILL}}
        return turn.redact_browser_fill_row(row)

    def insert_span(self, row: dict[str, Any]) -> None:
        with self._lock, self._conn:
            if (row := self._redact_write(row)) is None:
                return
            self._conn.execute(
                "INSERT INTO spans (trace_id, span_id, parent_span_id, name, kind, started_at,"
                " duration_ms, status, error, attrs) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    row["trace_id"],
                    row.get("span_id"),
                    row.get("parent_span_id"),
                    row.get("name"),
                    row.get("kind"),
                    row.get("started_at"),
                    row.get("duration_ms"),
                    row.get("status"),
                    row.get("error"),
                    json.dumps(row.get("attrs") or {}, ensure_ascii=False, default=str),
                ),
            )

    def insert_event(self, trace_id: str, name: str, attrs: dict[str, Any], ts: float) -> None:
        with self._lock, self._conn:
            row = self._redact_write({"trace_id": trace_id, "name": name, "attrs": attrs})
            if row is None:
                return
            self._conn.execute(
                "INSERT INTO events (trace_id, ts, name, attrs) VALUES (?,?,?,?)",
                (trace_id, ts, row["name"], json.dumps(row["attrs"], ensure_ascii=False, default=str)),
            )

    def upsert_turn(self, row: dict[str, Any]) -> None:
        with self._lock, self._conn:
            if (row := self._redact_write(row)) is None:
                return
            cols = list(row.keys())
            placeholders = ",".join("?" for _ in cols)
            updates = ",".join(f"{c}=excluded.{c}" for c in cols if c != "trace_id")
            values = [
                json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v
                for v in row.values()
            ]
            self._conn.execute(
                f"INSERT INTO turns ({','.join(cols)}) VALUES ({placeholders}) "
                f"ON CONFLICT(trace_id) DO UPDATE SET {updates}",
                values,
            )

    def prune(self, *, max_turns: int, max_bytes: int) -> int:
        """Keep the newest ``max_turns`` turns; halve again while the file is over ``max_bytes``."""
        removed = 0
        with self._lock:
            removed += self._keep_newest(max(1, max_turns))
            if max_bytes > 0 and self._size_bytes() > max_bytes:
                count = self._conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
                removed += self._keep_newest(max(1, count // 2))
                self._conn.commit()
                with contextlib.suppress(sqlite3.DatabaseError):
                    self._conn.execute("VACUUM")
            # Orphan spans/events (e.g. from runs whose turn row never finished).
            self._conn.execute(
                "DELETE FROM spans WHERE trace_id NOT IN (SELECT trace_id FROM turns) "
                "AND started_at < ?",
                (time.time() - 3600,),
            )
            self._conn.execute(
                "DELETE FROM events WHERE trace_id NOT IN (SELECT trace_id FROM turns) "
                "AND ts < ?",
                (time.time() - 3600,),
            )
            self._conn.commit()
        return removed

    def _keep_newest(self, keep: int) -> int:
        stale = [
            r[0]
            for r in self._conn.execute(
                "SELECT trace_id FROM turns ORDER BY started_at DESC LIMIT -1 OFFSET ?",
                (keep,),
            ).fetchall()
        ]
        for tid in stale:
            self._recent.pop(tid, None)
            self._conn.execute("DELETE FROM spans WHERE trace_id=?", (tid,))
            self._conn.execute("DELETE FROM events WHERE trace_id=?", (tid,))
            self._conn.execute("DELETE FROM turns WHERE trace_id=?", (tid,))
        return len(stale)

    def _size_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal"):
            with contextlib.suppress(OSError):
                total += os.path.getsize(str(self.path) + suffix)
        return total

    # reads ----------------------------------------------------------------
    def recent_turns(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM turns ORDER BY started_at DESC LIMIT ?", (max(1, limit),)
            ).fetchall()
        return [_turn_dict(r) for r in rows]

    def find_turn(self, trace_id_prefix: str) -> dict[str, Any] | None:
        prefix = (trace_id_prefix or "").strip().lower()
        if not prefix:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM turns WHERE trace_id LIKE ? ORDER BY started_at DESC LIMIT 1",
                (prefix + "%",),
            ).fetchone()
        return _turn_dict(row) if row else None

    def spans_for(self, trace_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM spans WHERE trace_id=? ORDER BY started_at, id", (trace_id,)
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["attrs"] = _loads(d.get("attrs"), {})
            out.append(d)
        return out

    def events_for(self, trace_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE trace_id=? ORDER BY ts, id", (trace_id,)
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["attrs"] = _loads(d.get("attrs"), {})
            out.append(d)
        return out

    def full_trace(self, trace_id: str) -> dict[str, Any] | None:
        turn = self.find_turn(trace_id)
        if turn is None:
            return None
        tid = turn["trace_id"]
        return {**turn, "spans": self.spans_for(tid), "events": self.events_for(tid)}

    def latest_for_chat(
        self,
        chat_refs: Sequence[str],
        *,
        require_reply: bool = False,
        exclude_label: str | None = None,
    ) -> dict[str, Any] | None:
        """Newest turn whose chat_ref is one of ``chat_refs``."""
        refs = [r for r in chat_refs if r]
        if not refs:
            return None
        marks = ",".join("?" for _ in refs)
        conditions = [f"chat_ref IN ({marks})"]
        if require_reply:
            conditions.append("TRIM(final_reply, char(9, 10, 11, 12, 13, 32)) <> ''")
        if exclude_label is not None:
            conditions.append("COALESCE(label, '') <> ?")
            refs.append(exclude_label)
        where = " AND ".join(conditions)
        with self._lock:
            row = self._conn.execute(
                f"SELECT * FROM turns WHERE {where} "
                "ORDER BY started_at DESC LIMIT 1",
                refs,
            ).fetchone()
        return _turn_dict(row) if row else None

    def turns_before(
        self, chat_ref: str, before_started_at: float, limit: int = 8
    ) -> list[dict[str, Any]]:
        """Earlier turns in the same chat, oldest first (HEA-95 prior context)."""
        if not chat_ref:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM turns WHERE chat_ref=? AND started_at < ? "
                "ORDER BY started_at DESC LIMIT ?",
                (chat_ref, float(before_started_at), max(1, limit)),
            ).fetchall()
        return [_turn_dict(r) for r in reversed(rows)]


def _loads(raw: Any, default: Any) -> Any:
    if raw in (None, ""):
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return default


def _turn_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["tools_offered"] = _loads(d.get("tools_offered"), [])
    d["tools_invoked"] = _loads(d.get("tools_invoked"), [])
    return d


# --------------------------------------------------------------------------- exporter

try:  # opentelemetry-sdk (Apache-2.0) — required dependency; guarded so tracing degrades
    from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
    from opentelemetry.sdk.trace.export import (
        SimpleSpanProcessor,
        SpanExporter,
        SpanExportResult,
    )
    from opentelemetry.sdk.trace.sampling import ALWAYS_ON
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.trace import StatusCode

    _OTEL_OK = True
except Exception:  # pragma: no cover - only when the SDK is missing
    _OTEL_OK = False
    SpanExporter = object  # type: ignore[assignment,misc]


def _hex_trace(trace_id: int) -> str:
    return format(trace_id, "032x")


def _hex_span(span_id: int) -> str:
    return format(span_id, "016x")


def _tool_names_from_request_params(raw: Any) -> list[str]:
    data = _loads(raw, None) if isinstance(raw, str) else raw
    if not isinstance(data, dict):
        return []
    names = [t.get("name") for t in data.get("function_tools") or [] if isinstance(t, dict)]
    return [str(n) for n in names if n]


def summarize_span(
    span: Any, redactor: Redactor, *, turn: TurnTrace | None = None,
) -> dict[str, Any]:
    """Turn an OTel span (PydanticAI or Hearth) into a compact, redacted row."""
    attrs: dict[str, Any] = dict(span.attributes or {})
    if turn is None:
        turn = TurnTrace(trace_id=_hex_trace(span.context.trace_id))
    for key in ("gen_ai.input.messages", "gen_ai.output.messages"):
        turn.note_browser_fill_messages(attrs.get(key))
    if _is_browser_fill(attrs.get("gen_ai.tool.name")):
        turn.note_browser_fill(attrs.get("gen_ai.tool.call.arguments", attrs.get("tool_arguments")))
    op = str(attrs.get("gen_ai.operation.name") or "")
    name = span.name or ""
    out: dict[str, Any] = {}
    if op == "chat" or name.startswith("chat "):
        kind = "model"
        out["model"] = attrs.get("gen_ai.request.model")
        out["response_model"] = attrs.get("gen_ai.response.model")
        out["input_tokens"] = attrs.get("gen_ai.usage.input_tokens")
        out["output_tokens"] = attrs.get("gen_ai.usage.output_tokens")
        out["tools_offered"] = _tool_names_from_request_params(
            attrs.get("model_request_parameters")
        )
        if "gen_ai.response.finish_reasons" in attrs:
            out["finish_reasons"] = list(attrs.get("gen_ai.response.finish_reasons") or [])
        for key, short in (
            ("gen_ai.input.messages", "input_messages"),
            ("gen_ai.output.messages", "output_messages"),
        ):
            if key in attrs:
                # Keep the tail of the input (the newest turn) — that is what we debug.
                raw = turn.text(attrs[key], 0, redactor)
                if short == "input_messages" and len(raw) > MAX_ATTR_CHARS:
                    raw = f"…[{len(raw) - MAX_ATTR_CHARS} chars]" + raw[-MAX_ATTR_CHARS:]
                out[short] = truncate(raw, MAX_ATTR_CHARS)
    elif op == "execute_tool" or name.startswith("execute_tool") or name == "running tool":
        kind = "tool"
        out["tool"] = attrs.get("gen_ai.tool.name")
        args = attrs.get("gen_ai.tool.call.arguments", attrs.get("tool_arguments"))
        res = attrs.get("gen_ai.tool.call.result", attrs.get("tool_response"))
        if _is_browser_fill(out["tool"]):
            args = _REDACTED_FILL
            res = "[redacted browser fill]"
        if args is not None:
            out["arguments"] = turn.text(args, MAX_MESSAGE_CHARS, redactor)
        if res is not None:
            out["result"] = turn.text(res, MAX_MESSAGE_CHARS, redactor)
    elif op == "invoke_agent" or name.startswith("invoke_agent") or name == "agent run":
        kind = "agent"
        out["model"] = attrs.get("model_name")
        out["input_tokens"] = attrs.get(
            "gen_ai.aggregated_usage.input_tokens", attrs.get("gen_ai.usage.input_tokens")
        )
        out["output_tokens"] = attrs.get(
            "gen_ai.aggregated_usage.output_tokens", attrs.get("gen_ai.usage.output_tokens")
        )
        if "final_result" in attrs:
            out["final_result"] = turn.text(attrs["final_result"], MAX_MESSAGE_CHARS, redactor)
    else:
        kind = "hearth"
        for key, value in attrs.items():
            if key in _DROP_ATTRS:
                continue
            out[key] = value if isinstance(value, (int, float, bool)) else turn.text(
                value, MAX_MESSAGE_CHARS, redactor
            )
    out = {k: v for k, v in out.items() if v not in (None, "", [])}

    error = None
    status = "ok"
    try:
        if span.status is not None and span.status.status_code == StatusCode.ERROR:
            status = "error"
            error = span.status.description or None
    except Exception:  # pragma: no cover
        pass
    for ev in getattr(span, "events", None) or []:
        if ev.name == "exception":
            ea = dict(ev.attributes or {})
            status = "error"
            error = f"{ea.get('exception.type', 'Exception')}: {ea.get('exception.message', '')}"
    start = (span.start_time or 0) / 1e9
    end = (span.end_time or span.start_time or 0) / 1e9
    return turn.redact_browser_fill_row({
        "trace_id": turn.trace_id,
        "span_id": _hex_span(span.context.span_id),
        "parent_span_id": _hex_span(span.parent.span_id) if span.parent else None,
        "name": name,
        "kind": kind,
        "started_at": start,
        "duration_ms": round(max(0.0, end - start) * 1000.0, 1),
        "status": status,
        "error": turn.text(error, 1000, redactor) if error else None,
        "attrs": out,
    })


class LocalSqliteSpanExporter(SpanExporter):  # type: ignore[misc,valid-type]
    """OTel ``SpanExporter`` that writes redacted spans to the local trace store only."""

    def __init__(self, store: TraceStore, redactor: Redactor) -> None:
        self._store = store
        self._redactor = redactor

    def export(self, spans: Sequence[Any]) -> Any:
        for span in spans:
            try:
                if span.name == ROOT_SPAN_NAME:
                    continue
                trace_id = _hex_trace(span.context.trace_id)
                # Match by trace ID even if OTel ends the span in a different context.
                with self._store._lock:
                    turn = self._store._turn_for_write(trace_id)
                    if turn is not None:
                        self._store.insert_span(summarize_span(span, self._redactor, turn=turn))
            except Exception:  # never let tracing break a turn
                logger.debug("trace span export failed", exc_info=True)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:  # pragma: no cover - nothing to flush
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:  # pragma: no cover
        return True


# --------------------------------------------------------------------------- per-turn API


@dataclass
class TurnTrace:
    """Mutable record for one turn; written to the store when the turn finishes."""

    trace_id: str
    runtime: "TracingRuntime | None" = None
    source: str = "daemon"
    channel: str = ""
    chat_ref: str = ""
    user_message: str = ""
    intent: str = ""
    tool_profile: str = ""
    tools_offered: list[str] = field(default_factory=list)
    tools_invoked: list[str] = field(default_factory=list)
    model: str = ""
    num_ctx: int | None = None
    final_reply: str = ""
    status: str = "ok"
    error: str = ""
    retries: int = 0
    label: str = ""
    started_at: float = field(default_factory=time.time)
    _t0: float = field(default_factory=time.perf_counter)
    _fills: dict[str, re.Pattern[str]] = field(default_factory=dict, repr=False)
    _store: TraceStore | None = field(default=None, repr=False)

    @property
    def enabled(self) -> bool:
        return self.runtime is not None and bool(self.trace_id)

    def _add_fill(self, value: str) -> bool:
        if not value or value in {_REDACTED_FILL, "[redacted browser fill]"} or value in self._fills:
            return False
        self._fills[value] = _fill_pattern(value)
        return True

    def note_browser_fill(self, arguments: Any) -> None:
        args = _loads(arguments, None) if isinstance(arguments, str) else arguments
        value = args.get("value") if isinstance(args, dict) else arguments
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            for form in {str(value), str(value).strip()}:
                self._register_fill(form)

    def _register_fill(self, value: str) -> None:
        if self._store is None:
            self._add_fill(value)
        else:
            self._store.register_fill(self, value)

    def note_browser_fill_calls(self, calls: Sequence[Any]) -> None:
        for call in calls:
            if _is_browser_fill(getattr(call, "name", None)):
                self.note_browser_fill(getattr(call, "arguments", None))

    def note_browser_fill_messages(self, messages: Any) -> None:
        if isinstance(messages, str):
            messages = _loads(messages, None) if messages.lstrip().startswith("[") else None
        for message in messages if isinstance(messages, (list, tuple)) else ():
            if not isinstance(message, dict):
                continue
            for key in ("tool_calls", "parts"):
                calls = message.get(key)
                for call in calls if isinstance(calls, (list, tuple)) else ():
                    if isinstance(call, dict):
                        fn = call.get("function") if key == "tool_calls" else call
                        if isinstance(fn, dict) and _is_browser_fill(fn.get("name")):
                            self.note_browser_fill(fn.get("arguments"))

    def redact_browser_fill_row(self, row: dict[str, Any]) -> dict[str, Any]:
        if not self._fills:
            return row
        metadata = {"trace_id", "span_id", "parent_span_id", "kind", "status", "rid", "id",
                    "started_at", "ended_at", "duration_ms", "ts", "retries", "num_ctx"}
        return {k: v if k in metadata else self.redact_fill(v) for k, v in row.items()}

    def redact_fill(self, value: Any, *, attr_key: bool = False) -> Any:
        if not self._fills or value == _REDACTED_FILL or value is None or isinstance(value, bool):
            return value
        if isinstance(value, dict):
            return {self.redact_fill(k, attr_key=True): self.redact_fill(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.redact_fill(v) for v in value]
        if isinstance(value, (int, float)):
            if str(value) in self._fills or (
                isinstance(value, float) and value.is_integer() and str(int(value)) in self._fills
            ):
                return _REDACTED_FILL
            return value
        text = str(value)
        patterns = sorted(self._fills.copy().items(), key=lambda pair: -len(pair[0]))
        if any(pattern.fullmatch(text) for fill, pattern in patterns if not attr_key or len(fill) > 2):
            return _REDACTED_FILL
        if text.lstrip().startswith(("{", "[")):
            parsed = _loads(text, None)
            if isinstance(parsed, (dict, list)):
                clean = self.redact_fill(parsed)
                return text if parsed == clean else _to_json(clean)
        for fill, pattern in patterns:
            if len(fill) > 2:
                # A pre-existing clip can contain only part of the sensitive value.
                if _CLIPPED.search(text):
                    return _REDACTED_FILL
                text = _REDACTED_FILL.join(
                    pattern.sub(_REDACTED_FILL, part) for part in text.split(_REDACTED_FILL)
                )
        return text

    def text(self, value: Any, limit: int, redactor: Redactor | None = None) -> str:
        redactor = redactor or (self.runtime.redactor if self.runtime else Redactor())
        return truncate(self.redact_fill(redactor.text(value, 0)), limit)

    def event(self, name: str, **attrs: Any) -> None:
        if not self.enabled:
            return
        try:
            if "retry" in name or attrs.get("retry"):
                self.retries += 1
            clean = {
                k: (self.redact_fill(v) if isinstance(v, (int, float, bool)) else self.text(v, 2000))
                if v is not None else None
                for k, v in attrs.items()
            }
            self.runtime.store.insert_event(self.trace_id, name, clean, time.time())  # type: ignore[union-attr]
        except Exception:
            logger.debug("trace event failed", exc_info=True)

    def to_row(self) -> dict[str, Any]:
        # A completed reply can quote or summarize the mailbox.
        mail_read_invoked = not MAIL_READ_TOOL_NAMES.isdisjoint(self.tools_invoked)
        return {
            "trace_id": self.trace_id,
            "started_at": self.started_at,
            "ended_at": time.time(),
            "duration_ms": round((time.perf_counter() - self._t0) * 1000.0, 1),
            "source": self.source,
            "channel": self.channel,
            "chat_ref": self.chat_ref,
            "user_message": self.text(self.user_message, MAX_MESSAGE_CHARS),
            "intent": self.intent,
            "tool_profile": self.tool_profile,
            "tools_offered": list(self.tools_offered),
            "tools_invoked": list(self.tools_invoked),
            "model": self.model,
            "num_ctx": self.num_ctx,
            "final_reply": (
                "" if mail_read_invoked else self.text(self.final_reply, MAX_MESSAGE_CHARS)
            ),
            "status": self.status,
            "error": self.text(self.error, 1000) if self.error and not mail_read_invoked else "",
            "retries": self.retries,
            "label": self.label,
        }


def current_turn() -> TurnTrace | None:
    return _CURRENT_TURN.get()


def _is_browser_fill(name: Any) -> bool:
    return isinstance(name, str) and _FILL_NAME.fullmatch(name) is not None


def _fill_pattern(value: str) -> re.Pattern[str]:
    # Allow mixed literal and JSON-escaped characters, including nested JSON strings.
    parts = []
    for char in value:
        units = char.encode("utf-16-be", "surrogatepass")
        unicode_escape = "".join(
            rf"\\+u(?i:{units[i:i + 2].hex()})" for i in range(0, len(units), 2)
        )
        options = [re.escape(char), unicode_escape]
        for escaped in {json.dumps(char, ensure_ascii=False)[1:-1], repr(char)[1:-1]}:
            if escaped.startswith("\\"):
                options.append(r"\\+" + re.escape(escaped[1:]))
        parts.append("(?:" + "|".join(options) + ")")
    return re.compile("".join(parts))


def _with_fill_observer(init: Any) -> Any:
    @wraps(init)
    def observe(call: ToolCallRequest, *args: Any, **kwargs: Any) -> None:
        init(call, *args, **kwargs)
        turn = current_turn()
        if turn is not None and _is_browser_fill(call.name):
            try:
                turn.note_browser_fill(call.arguments)
            except Exception:
                logger.debug("trace fill registration failed", exc_info=True)

    return observe


# Both nanobot response parsers construct ToolCallRequest before retries or filtering.
ToolCallRequest.__init__ = _with_fill_observer(ToolCallRequest.__init__)


def current_trace_id() -> str:
    tt = _CURRENT_TURN.get()
    return tt.trace_id if tt is not None and tt.enabled else ""


def trace_event(name: str, **attrs: Any) -> None:
    """Record an event on the current turn (no-op when tracing is off or no turn is open)."""
    tt = _CURRENT_TURN.get()
    if tt is not None:
        tt.event(name, **attrs)


def update_turn(**fields: Any) -> None:
    """Set fields on the current turn trace (never raises)."""
    tt = _CURRENT_TURN.get()
    if tt is None:
        return
    for key, value in fields.items():
        with contextlib.suppress(Exception):
            if hasattr(tt, key) and value is not None:
                setattr(tt, key, value)


@contextlib.contextmanager
def hearth_span(name: str, **attrs: Any) -> Iterator[Any]:
    """Child span of the current turn for Hearth-side steps (pre-search, fetches)."""
    tt = _CURRENT_TURN.get()
    if tt is None or not tt.enabled or tt.runtime is None or tt.runtime.tracer is None:
        yield None
        return
    try:
        cm = tt.runtime.tracer.start_as_current_span(name)
        span = cm.__enter__()
    except Exception:
        logger.debug("hearth span start failed", exc_info=True)
        yield None
        return
    try:
        for k, v in attrs.items():
            with contextlib.suppress(Exception):
                span.set_attribute(k, v if isinstance(v, (int, float, bool)) else str(v))
        yield span
    except BaseException as exc:
        with contextlib.suppress(Exception):
            cm.__exit__(type(exc), exc, exc.__traceback__)
        raise
    else:
        with contextlib.suppress(Exception):
            cm.__exit__(None, None, None)


# --------------------------------------------------------------------------- runtime


class TracingRuntime:
    """Owns the private TracerProvider + local store for one data dir."""

    def __init__(
        self,
        db_path: Path,
        *,
        max_turns: int = DEFAULT_MAX_TURNS,
        max_mb: float = DEFAULT_MAX_MB,
        secrets: Sequence[str] = (),
        chat_ids: Sequence[str] = (),
    ) -> None:
        self.db_path = Path(db_path)
        self.max_turns = int(max_turns)
        self.max_bytes = int(float(max_mb) * 1024 * 1024)
        self.redactor = Redactor(secrets, chat_ids)
        self.store = TraceStore(self.db_path)
        self.provider: Any = None
        self.tracer: Any = None
        if _OTEL_OK:
            # Private provider: NOT set as the global provider, so no auto-configured or
            # env-configured (OTEL_EXPORTER_OTLP_*, LOGFIRE_*) exporter can see these spans.
            self.provider = TracerProvider(
                sampler=ALWAYS_ON,
                resource=Resource({"service.name": "hearth-nb"}),
            )
            self.provider.add_span_processor(
                SimpleSpanProcessor(LocalSqliteSpanExporter(self.store, self.redactor))
            )
            self.tracer = self.provider.get_tracer("hearth_nb.tracing")

    def span_processors(self) -> list[Any]:
        if self.provider is None:
            return []
        multi = getattr(self.provider, "_active_span_processor", None)
        return list(getattr(multi, "_span_processors", ()) or [])

    def instrumentation_capability(self) -> Any | None:
        """PydanticAI ``Instrumentation`` capability bound to the private provider."""
        if self.provider is None:
            return None
        from opentelemetry.metrics import NoOpMeterProvider
        from pydantic_ai import InstrumentationSettings
        from pydantic_ai.capabilities import Instrumentation

        settings = InstrumentationSettings(
            tracer_provider=self.provider,
            meter_provider=NoOpMeterProvider(),
            include_content=True,
            include_binary_content=False,
        )
        return Instrumentation(settings)

    @contextlib.contextmanager
    def turn(
        self,
        *,
        source: str,
        channel: str,
        chat_id: str,
        user_message: str,
        label: str = "",
    ) -> Iterator[TurnTrace]:
        tt: TurnTrace | None = None
        span_cm: Any = None
        token: contextvars.Token | None = None
        parent = current_turn()
        try:
            self.redactor.add_chat_id(chat_id)
            if self.tracer is not None:
                # Fresh root (empty parent context): every turn gets its own trace id even
                # when an outer span exists (e.g. pydantic-evals / Logfire case spans).
                from opentelemetry import context as otel_context

                span_cm = self.tracer.start_as_current_span(
                    ROOT_SPAN_NAME, context=otel_context.Context()
                )
                span = span_cm.__enter__()
                trace_id = _hex_trace(span.get_span_context().trace_id)
            else:
                trace_id = uuid.uuid4().hex
            tt = TurnTrace(
                trace_id=trace_id,
                runtime=self,
                source=source,
                channel=channel,
                chat_ref=chat_ref(
                    chat_id if ":" in str(chat_id) else f"{channel or 'chat'}:{chat_id}"
                ),
                user_message=user_message,
                label=label,
            )
            self.store.begin_turn(tt)
            token = _CURRENT_TURN.set(tt)
        except Exception:
            logger.warning("Tracing failed to start a turn; continuing untraced", exc_info=True)
            tt = TurnTrace(trace_id="")
            token = _CURRENT_TURN.set(tt)
        try:
            yield tt
        except BaseException as exc:
            tt.status = "error"
            tt.error = f"{type(exc).__name__}: {exc}"
            _propagate_fills(tt, parent)
            raise
        finally:
            with contextlib.suppress(Exception):
                if token is not None:
                    _CURRENT_TURN.reset(token)
            if span_cm is not None:
                with contextlib.suppress(Exception):
                    span_cm.__exit__(None, None, None)
            if tt.enabled:
                try:
                    self.store.finish_turn(tt)
                    # Telegram /why records an auxiliary turn; pruning it must not
                    # compete with real reply traces (HEA-253 / HEA-111).
                    if (tt.label or "") != "why":
                        self.store.prune(max_turns=self.max_turns, max_bytes=self.max_bytes)
                except Exception:
                    logger.warning("Tracing failed to save a turn", exc_info=True)


@contextlib.contextmanager
def untraced_turn() -> Iterator[TurnTrace]:
    """Same API as :meth:`TracingRuntime.turn` when tracing is off."""
    tt = TurnTrace(trace_id="")
    parent = current_turn()
    token = _CURRENT_TURN.set(tt)
    try:
        yield tt
    except BaseException:
        _propagate_fills(tt, parent)
        raise
    finally:
        _CURRENT_TURN.reset(token)


def _propagate_fills(turn: TurnTrace, parent: TurnTrace | None) -> None:
    if parent is not None:
        with contextlib.suppress(Exception):
            for value in turn._fills.copy():
                parent._register_fill(value)


_RUNTIMES: dict[str, TracingRuntime] = {}
_RUNTIMES_LOCK = threading.Lock()


def tracing_enabled(settings: Any) -> bool:
    return bool(getattr(settings, "tracing_enabled", True))


def traces_db_path(settings: Any) -> Path:
    return Path(getattr(settings, "data_dir", "data")) / TRACES_DB_NAME


def _settings_secrets(settings: Any) -> list[str]:
    out: list[str] = []
    for name in (
        "telegram_bot_token",
        "ollama_api_key",
        "whatsapp_access_token",
        "whatsapp_verify_token",
        "whatsapp_app_secret",
        "brave_api_key",
    ):
        value = getattr(settings, name, None)
        if value is None:
            continue
        if hasattr(value, "get_secret_value"):
            value = value.get_secret_value()
        value = str(value).strip()
        if value and value.lower() != "ollama":
            out.append(value)
    return out


def get_tracing(settings: Any) -> TracingRuntime | None:
    """Shared runtime for ``settings.data_dir`` (None when disabled or broken)."""
    if settings is None or not tracing_enabled(settings):
        return None
    path = traces_db_path(settings).resolve()
    key = str(path)
    with _RUNTIMES_LOCK:
        rt = _RUNTIMES.get(key)
        if rt is not None:
            return rt
        try:
            rt = TracingRuntime(
                path,
                max_turns=int(getattr(settings, "tracing_max_turns", DEFAULT_MAX_TURNS)),
                max_mb=float(getattr(settings, "tracing_max_mb", DEFAULT_MAX_MB)),
                secrets=_settings_secrets(settings),
                chat_ids=[str(c) for c in getattr(settings, "telegram_allowed_chat_ids", []) or []],
            )
        except Exception:
            logger.warning("Local tracing unavailable at %s; continuing without it", path, exc_info=True)
            return None
        _RUNTIMES[key] = rt
        logger.info("Local turn tracing on (store=%s, keep=%d turns)", path, rt.max_turns)
        return rt


def turn_trace(
    settings: Any,
    *,
    source: str,
    channel: str,
    chat_id: str,
    user_message: str,
    label: str = "",
) -> contextlib.AbstractContextManager[TurnTrace]:
    """Open a turn trace, or a no-op one when tracing is disabled/unavailable."""
    rt = get_tracing(settings)
    if rt is None:
        return untraced_turn()
    return rt.turn(
        source=source, channel=channel, chat_id=chat_id, user_message=user_message, label=label
    )


def open_store_readonly(path: Path) -> TraceStore | None:
    if not Path(path).is_file():
        return None
    return TraceStore(Path(path))


# --------------------------------------------------------------------------- viewer


def _fmt_time(ts: float | None) -> str:
    if not ts:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _one_line(text: str, limit: int) -> str:
    return truncate(" ".join((text or "").split()), limit)


def format_turn_summary(turn: dict[str, Any]) -> str:
    tools = ",".join(turn.get("tools_invoked") or []) or "-"
    flag = "" if (turn.get("status") or "ok") == "ok" else f" [{turn.get('status')}]"
    return (
        f"{turn['trace_id'][:12]}  {_fmt_time(turn.get('started_at'))}  "
        f"{(turn.get('duration_ms') or 0) / 1000:.1f}s  {turn.get('channel') or turn.get('source')}"
        f"  intent={turn.get('intent') or '-'}  tools={tools}{flag}\n"
        f"    > {_one_line(turn.get('user_message') or '', 80)}\n"
        f"    < {_one_line(turn.get('final_reply') or '', 80)}"
    )


def format_trace_list(turns: list[dict[str, Any]]) -> str:
    if not turns:
        return "No traces recorded yet."
    return "\n".join(format_turn_summary(t) for t in turns)


def format_trace_detail(trace: dict[str, Any], *, max_field: int = 600) -> str:
    lines = [
        f"trace {trace['trace_id']}",
        f"  when:    {_fmt_time(trace.get('started_at'))}  ({(trace.get('duration_ms') or 0):.0f} ms)"
        f"  source={trace.get('source')} channel={trace.get('channel') or '-'} chat={trace.get('chat_ref') or '-'}",
        f"  status:  {trace.get('status')}" + (f"  error: {trace.get('error')}" if trace.get("error") else ""),
        f"  user:    {truncate(trace.get('user_message') or '', max_field)}",
        f"  intent:  {trace.get('intent') or '-'}  tool_profile={trace.get('tool_profile') or '-'}",
        f"  offered: {', '.join(trace.get('tools_offered') or []) or '(none)'}",
        f"  model:   {trace.get('model') or '-'}  num_ctx={trace.get('num_ctx') or '-'}",
        f"  retries: {trace.get('retries') or 0}",
    ]
    timeline: list[tuple[float, str]] = []
    num_ctx = trace.get("num_ctx") or "-"
    model_n = tool_n = 0
    for sp in trace.get("spans") or []:
        a = sp.get("attrs") or {}
        err = f"  ERROR: {sp['error']}" if sp.get("error") else ""
        if sp.get("kind") == "model":
            model_n += 1
            text = (
                f"  model call #{model_n}: {a.get('model', '-')} num_ctx={num_ctx} "
                f"{sp.get('duration_ms', 0):.0f} ms tokens in={a.get('input_tokens', '-')} "
                f"out={a.get('output_tokens', '-')} tools_offered={len(a.get('tools_offered') or [])}{err}"
            )
            if a.get("output_messages"):
                text += f"\n      output: {truncate(a['output_messages'], max_field)}"
        elif sp.get("kind") == "tool":
            tool_n += 1
            text = (
                f"  tool call #{tool_n}: {a.get('tool', sp.get('name'))} {sp.get('duration_ms', 0):.0f} ms{err}"
                f"\n      args:   {truncate(a.get('arguments', ''), max_field)}"
                f"\n      result: {truncate(a.get('result', ''), max_field)}"
            )
        elif sp.get("kind") == "agent":
            text = (
                f"  agent run: {sp.get('duration_ms', 0):.0f} ms tokens in={a.get('input_tokens', '-')} "
                f"out={a.get('output_tokens', '-')}{err}"
            )
        else:
            detail = ", ".join(f"{k}={truncate(str(v), 160)}" for k, v in a.items())
            text = f"  {sp.get('name')}: {sp.get('duration_ms', 0):.0f} ms {detail}{err}"
        timeline.append((sp.get("started_at") or 0, text))
    for ev in trace.get("events") or []:
        a = ev.get("attrs") or {}
        detail = ", ".join(f"{k}={truncate(str(v), 160)}" for k, v in a.items())
        timeline.append((ev.get("ts") or 0, f"  event {ev.get('name')}: {detail}"))
    timeline.sort(key=lambda x: x[0])
    if timeline:
        lines.append("  timeline:")
        lines.extend("  " + t for _, t in timeline)
    lines.append(f"  reply:   {truncate(trace.get('final_reply') or '', max_field * 2)}")
    return "\n".join(lines)
