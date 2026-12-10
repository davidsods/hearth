"""Hermetic twins of evals/features/hea253-review-followups.yaml."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from hearth_nb.app import load_settings
from hearth_nb.document_memory import document_memory_store
from hearth_nb.document_turn import document_view_for_chat_turn
from hearth_nb.documents.sheets import parse_tabular_file, table_to_payload
from hearth_nb.spreadsheet_turn import try_resolve_stored_spreadsheet_aggregate
from hearth_nb.turn_policy import route_turn

_REPO = Path(__file__).resolve().parents[2]
_CASES = yaml.safe_load((_REPO / "evals/features/hea253-review-followups.yaml").read_text())["cases"]


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_feature_eval_case(case: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    meta = dict(case.get("metadata") or {})
    flag = meta.get("flag")
    if isinstance(flag, str) and flag.strip():
        monkeypatch.setenv(flag.strip(), "1")
    for key, value in meta.items():
        if isinstance(key, str) and key.startswith("HEARTH_NB_"):
            monkeypatch.setenv(key, str(value))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    settings = load_settings()
    chat_id = "eval-chat"
    pre = case["inputs"].get("pre_document") or {}
    text = str(pre.get("text") or "")
    filename = str(pre.get("filename") or "doc.csv")
    kind = str(pre.get("kind") or "text")
    memory = document_memory_store(settings.data_dir)
    if kind == "csv":
        csv_path = tmp_path / filename
        csv_path.write_text(text, encoding="utf-8")
        parsed = parse_tabular_file(
            csv_path, filename=filename, mime_type="text/csv", max_bytes=1024 * 1024
        )
        assert parsed.ok and parsed.table is not None
        memory.upsert_thread_document(
            chat_id,
            file_key="sheet",
            filename=filename,
            kind="csv",
            segments=[text],
            chars_total=len(text),
            pages_total=1,
            table_payload=table_to_payload(parsed.table),
        )
    else:
        memory.upsert_thread_document(
            chat_id,
            file_key="doc",
            filename=filename,
            kind=kind,
            segments=[text],
            chars_total=len(text),
            pages_total=1,
        )

    prompt = case["inputs"]["prompt"]
    behavior = next(
        ev["HearthBehaviorCheck"] for ev in case["evaluators"] if "HearthBehaviorCheck" in ev
    )
    if case["name"].startswith("sheets-"):
        reply = try_resolve_stored_spreadsheet_aggregate(
            prompt, data_dir=settings.data_dir, chat_id=chat_id
        )
    else:
        view, _ = document_view_for_chat_turn(
            prompt,
            settings=settings,
            chat_id=chat_id,
            turn_route=route_turn(prompt),
        )
        assert view is not None
        reply = view.excerpt

    assert reply is not None
    for needle in behavior.get("require_substrings") or []:
        assert needle in reply, reply