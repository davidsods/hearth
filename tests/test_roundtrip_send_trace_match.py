"""Round-trip trace lookup finds HEA-53 send turns stored as a redacted placeholder."""

from __future__ import annotations

import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
for extra in (REPO / "src", REPO / "hearth-nb" / "src", REPO / "hearth-nb-dev" / "src"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from hearth_nb_dev.telegram_roundtrip import SqliteTraceSource  # noqa: E402


def _turn(trace_id: str, started: float, message: str) -> dict:
    return {
        "trace_id": trace_id,
        "started_at": started,
        "ended_at": started + 1,
        "duration_ms": 10,
        "source": "hearth-nb",
        "channel": "telegram",
        "chat_ref": "telegram:deadbeef00",
        "user_message": message,
        "intent": "gated_send",
        "tool_profile": "all",
        "tools_offered": ["send_outbound_message"],
        "tools_invoked": ["send_outbound_message"],
        "model": "llama3.2",
        "num_ctx": 8192,
        "final_reply": "ok",
        "status": "ok",
        "error": "",
        "retries": 0,
        "label": "",
    }


def _source(tmp_path: Path, message: str) -> tuple[SqliteTraceSource, float]:
    from hearth_daemon.tracing import TraceStore

    db = tmp_path / "traces.db"
    started = time.time()
    store = TraceStore(db)
    store.upsert_turn(_turn("a" * 32, started, message))
    store.close()
    return SqliteTraceSource(db), started


def test_finds_redacted_send_turn(tmp_path: Path) -> None:
    # HEA-265: a redacted send is found only for a known chat with the send opt-in.
    source, started = _source(tmp_path, "[send request redacted]")
    assert source.find_trace("Please send a message to Bob saying hello from me", started) is None
    scoped = SqliteTraceSource(source.path, chat_ref="telegram:deadbeef00")
    trace = scoped.find_trace(
        "Please send a message to Bob saying hello from me", started, expect_send=True
    )
    assert trace is not None
    assert trace["tools_invoked"] == ["send_outbound_message"]


def test_placeholder_does_not_match_non_send_message(tmp_path: Path) -> None:
    source, started = _source(tmp_path, "[send request redacted]")
    assert source.find_trace("translate to Spanish: Good morning", started - 1) is None


def test_exact_message_still_matches(tmp_path: Path) -> None:
    msg = "Please send a message to Bob saying hello from me"
    source, started = _source(tmp_path, msg)
    assert source.find_trace(msg, started + 1) is not None


def test_exact_message_takes_priority_over_earlier_redacted_turn(tmp_path: Path) -> None:
    from hearth_daemon.tracing import TraceStore

    message = "Search my email for receipts"
    source, started = _source(tmp_path, "[send request redacted]")
    exact_id = "b" * 32
    store = TraceStore(source.path)
    try:
        store.upsert_turn(_turn(exact_id, started + 1, message))
    finally:
        store.close()

    trace = source.find_trace(message, started - 1)
    assert trace is not None
    assert trace["trace_id"] == exact_id


def test_redacted_turn_before_case_start_is_ignored(tmp_path: Path) -> None:
    source, started = _source(tmp_path, "[send request redacted]")
    assert source.find_trace("Please send a message to Bob", started + 1) is None
