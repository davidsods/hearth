"""HEA-113: make_spreadsheet writer, edits, routing, retry and idempotency (hermetic)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from openpyxl import load_workbook

from hearth_nb import spreadsheet_make_turn as turn
from hearth_nb.documents.make_sheet import Spec, spec_from_table, write_xlsx
from hearth_nb.documents.sheets import TableData
from hearth_nb.finalize_reply import finalize_turn_reply

_BUDGET = {
    "title": "Budget",
    "sheets": [{
        "name": "Month",
        "columns": [
            {"name": "Item"},
            {"name": "Cost", "type": "currency"},
            {"name": "Qty", "type": "number"},
            {"name": "Line", "type": "number", "formula": {"op": "product", "columns": ["Cost", "Qty"]}},
            {"name": "Due", "type": "date"},
        ],
        "rows": [["Rent", "1,500", 1, None, "2026-12-01"], ["=1+1", 20.5, 2, None, None]],
        "totals": ["Line"],
    }],
}


def _client(*replies: object) -> tuple[httpx.AsyncClient, list[dict]]:
    seen: list[dict] = []
    queue = list(replies)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": json.dumps(queue.pop(0))}})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


def _run(tmp_path: Path, text: str, **kwargs: object) -> str | None:
    settings = SimpleNamespace(
        data_dir=tmp_path, ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="fake", ollama_num_ctx=4096,
    )
    state = kwargs.pop("state", SimpleNamespace(tool_results=[]))
    hook = SimpleNamespace(record_deterministic_tool=lambda *a, **k: None)
    return asyncio.run(turn.try_make_spreadsheet_turn(
        text, settings=settings, chat_id="42", state=state, tracing_hook=hook, **kwargs
    ))


@pytest.fixture
def flag_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(turn.FLAG, "1")


def test_flag_off_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(turn.FLAG, raising=False)
    assert _run(tmp_path, "make me a budget sheet") is None
    assert list(tmp_path.iterdir()) == []


def test_eval_phrasings_route() -> None:
    lines = (Path(__file__).parent / "fixtures" / "hea113_make_spreadsheet_eval.yaml").read_text().splitlines()
    cases: dict[str, list[str]] = {}
    for line in lines:
        if line.endswith(":") and not line.startswith(("#", " ")):
            current = cases.setdefault(line[:-1], [])
        elif line.startswith("  - "):
            current.append(json.loads(line[4:]))
    assert all(turn._CREATE.match(t) for t in cases["make"])
    assert all(turn._EDIT.match(t) and not turn._NOT_A_SHEET.search(t) for t in cases["edit"])
    for t in cases["ignore"]:
        assert not turn._CREATE.match(t), t
        assert not turn._EDIT.match(t) or turn._NOT_A_SHEET.search(t), t


def test_written_types_and_formulas(tmp_path: Path) -> None:
    write_xlsx(Spec.model_validate(_BUDGET), tmp_path / "b.xlsx")
    ws = load_workbook(tmp_path / "b.xlsx")["Month"]
    assert (ws["B2"].value, ws["D2"].value, ws["D4"].value) == (1500, "=B2*C2", "=SUM(D2:D3)")
    assert ws["E2"].value == datetime(2026, 12, 1) and ws["A4"].value == "Total"
    assert ws["A3"].value == "=1+1" and ws["A3"].data_type == "s"


def test_uploaded_table_keeps_numbers_and_leading_zeros() -> None:
    spec = spec_from_table("u", TableData(headers=("Zip", "Cost"), rows=(("007", "$5"), ("010", "$1,200"))))
    assert [c.type for c in spec.sheets[0].columns] == ["text", "currency"]
    assert spec.sheets[0].rows[1] == ["010", 1200]


def test_make_then_edit_keeps_original_and_dedupes(tmp_path: Path, flag_on: None) -> None:
    client, seen = _client(_BUDGET)
    state = SimpleNamespace(tool_results=[])
    reply = _run(tmp_path, "make me a budget sheet as csv", client=client, source_message_id="1", state=state)
    folder = tmp_path / "files" / "42"
    original = (folder / "Budget-v1.xlsx").read_bytes()
    assert "Budget-v1.csv" in reply and "'=1+1,20.5,2,41" in (folder / "Budget-v1.csv").read_text()
    assert finalize_turn_reply("make me a budget sheet", reply, tool_results=state.tool_results) == reply
    assert _run(tmp_path, "make me a budget sheet as csv", client=client, source_message_id="1") == reply
    assert len(seen) == 1 and not list(folder.glob("*v2*"))

    _run(tmp_path, "rename column cost to Price", client=client, source_message_id="2")
    ws = load_workbook(folder / "Budget-v2.xlsx")["Month"]
    assert ws["B1"].value == "Price" and ws["D2"].value == "=B2*C2"
    assert (folder / "Budget-v1.xlsx").read_bytes() == original


def test_newer_upload_is_edited_and_not_overwritten(
    tmp_path: Path, flag_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = _client(_BUDGET)
    _run(tmp_path, "make me a budget sheet", client=client)
    upload = SimpleNamespace(
        filename="mine.csv", kind="csv", table=TableData(headers=("Item", "Cost"), rows=(("a", "2"),))
    )
    store = SimpleNamespace(get_thread_document=lambda chat_id: upload)
    monkeypatch.setattr(turn, "document_memory_store", lambda data_dir: store)
    assert "values only" in _run(tmp_path, "add totals")
    assert load_workbook(tmp_path / "files" / "42" / "mine-v1.xlsx").active["B3"].value == "=SUM(B2:B2)"
    # The next follow-up edits Hearth's new version, which already has totals.
    assert "values only" not in _run(tmp_path, "add a column for totals")
    assert (tmp_path / "files" / "42" / "mine-v2.xlsx").exists()


def test_invalid_schema_retries_once_then_fails_honestly(tmp_path: Path, flag_on: None) -> None:
    client, seen = _client({"title": "x"}, _BUDGET)
    assert "I made" in _run(tmp_path / "a", "make a spreadsheet of rent", client=client)
    assert len(seen) == 2
    client, seen = _client({"title": "x"}, {"nope": 1}, _BUDGET)
    reply = _run(tmp_path / "b", "make a spreadsheet of rent", client=client)
    assert reply == turn.FAILED and len(seen) == 2
    assert not (tmp_path / "b" / "files").exists()


def test_telegram_send_failure_is_honest_and_retried(
    tmp_path: Path, flag_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcomes, sent = [False, True], []

    async def fake_send(chat_id: str, path: Path) -> bool:
        sent.append(path.name)
        return outcomes.pop(0)

    monkeypatch.setattr(turn, "send_telegram_file", fake_send)
    client, _ = _client(_BUDGET)
    kwargs = {"client": client, "channel": "telegram", "source_message_id": "9"}
    assert "failed" in _run(tmp_path, "make me a budget sheet", **kwargs)
    assert "Sent Budget-v1.xlsx" in _run(tmp_path, "make me a budget sheet", **kwargs)
    _run(tmp_path, "make me a budget sheet", **kwargs)
    assert sent == ["Budget-v1.xlsx", "Budget-v1.xlsx"]


def test_edit_without_a_sheet_falls_through(tmp_path: Path, flag_on: None) -> None:
    assert _run(tmp_path, "add totals") is None
