"""HEA-139 part 2: hearth-nb eval capture from traces.db."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from hearth_nb import tracing
from hearth_nb_dev.eval.capture import (
    format_personal_preview,
    load_draft_from_store,
    render_yaml,
    run_capture,
    write_draft,
)

TRACE_ID = "a" * 32
CHAT_REF = "hearth-nb:capture-test"


def _seed(store: tracing.TraceStore) -> None:
    now = time.time()
    store.begin_turn(tracing.TurnTrace(TRACE_ID))
    store.upsert_turn(
        {
            "trace_id": TRACE_ID,
            "started_at": now,
            "ended_at": now + 1,
            "duration_ms": 1000.0,
            "source": "hearth-nb",
            "channel": "hearth-nb",
            "chat_ref": CHAT_REF,
            "user_message": "Search for who invented the telephone.",
            "intent": "web_research",
            "tool_profile": "all",
            "tools_offered": ["search_web"],
            "tools_invoked": [],
            "model": "llama3.2",
            "num_ctx": 4096,
            "final_reply": "I am not able to look that up.",
            "status": "ok",
            "error": "",
            "retries": 0,
            "label": "",
        }
    )
    store.insert_span(
        {
            "trace_id": TRACE_ID,
            "span_id": "span1",
            "parent_span_id": None,
            "name": "chat llama3.2",
            "kind": "model",
            "started_at": now,
            "duration_ms": 50.0,
            "status": "ok",
            "error": None,
            "attrs": {"model": "llama3.2", "input_tokens": 10, "output_tokens": 3},
        }
    )


def _assert_capture_yaml_shape(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert "name: hearth-captured" in text
    assert "cases:" in text
    assert "evaluators:" in text
    assert "ExpectedToolsCheck" in text
    assert "HearthBehaviorCheck" in text
    assert "telephone" in text.lower()


def test_capture_writes_valid_draft_yaml(tmp_path: Path) -> None:
    db = tmp_path / "traces.db"
    store = tracing.TraceStore(db)
    try:
        _seed(store)
        draft = load_draft_from_store(store, TRACE_ID)
        path = write_draft(draft, tmp_path / "captured")
        _assert_capture_yaml_shape(path)
    finally:
        store.close()


def test_capture_prints_personal_data_before_save(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "traces.db"
    store = tracing.TraceStore(db)
    try:
        _seed(store)
        preview = format_personal_preview(load_draft_from_store(store, TRACE_ID))
        assert "Search for who invented the telephone." in preview
        assert "Personal data" in preview
    finally:
        store.close()
    code = run_capture(
        [
            TRACE_ID[:8],
            "--db",
            str(db),
            "--out",
            str(tmp_path / "out"),
        ]
    )
    captured = capsys.readouterr()
    assert code == 2
    assert "Search for who invented the telephone." in captured.out
    assert "Not saved" in captured.err


def test_capture_yes_writes_draft(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "traces.db"
    store = tracing.TraceStore(db)
    try:
        _seed(store)
    finally:
        store.close()
    out_dir = tmp_path / "drafts"
    code = run_capture(
        [
            TRACE_ID,
            "--yes",
            "--db",
            str(db),
            "--out",
            str(out_dir),
        ]
    )
    assert code == 0
    capsys.readouterr()
    written = list(out_dir.glob("*.yaml"))
    assert len(written) == 1
    text = written[0].read_text(encoding="utf-8")
    assert "hearth-captured" in text
    store2 = tracing.TraceStore(db)
    try:
        assert render_yaml(load_draft_from_store(store2, TRACE_ID)) == text
    finally:
        store2.close()