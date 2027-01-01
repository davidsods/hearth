"""HEA-113: make_spreadsheet writer, edits, routing, retry and idempotency (hermetic)."""

from __future__ import annotations

import asyncio
import csv
import json
import stat
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from openpyxl import load_workbook

from hearth_nb import spreadsheet_make_turn as turn
from hearth_nb.documents.make_sheet import Spec, spec_from_table, write_csv, write_xlsx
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
        assert request.url.path == "/api/chat"
        seen.append(json.loads(request.content))
        reply = queue.pop(0)
        if isinstance(reply, httpx.Response):
            return reply
        content = reply if isinstance(reply, str) else json.dumps(reply)
        return httpx.Response(200, json={"message": {"content": content}})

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
    assert ws["A3"].value == "'=1+1" and ws["A3"].data_type == "s"


def test_export_neutralizes_formulas_after_leading_whitespace_and_controls(tmp_path: Path) -> None:
    header = " \t=1+1"
    risky = [' =HYPERLINK("https://example.com")', "\t=cmd", "\r\n+1", "\xa0-5", "\x7f \t@SUM(A1)"]
    safe = " \t plain text"
    spec = Spec.model_validate({
        "title": "Export",
        "sheets": [{
            "columns": [{"name": header}, {"name": "Number", "type": "number"}],
            "rows": [[value, -5] for value in [*risky, safe]],
        }],
    })
    expected = ["'" + value for value in [header, *risky]] + [safe]

    csv_path = tmp_path / "export.csv"
    write_csv(spec.sheets[0], csv_path)
    with csv_path.open(newline="", encoding="utf-8") as handle:
        csv_rows = list(csv.reader(handle))
    assert [row[0] for row in csv_rows] == expected
    assert all(row[1] == "-5" for row in csv_rows[1:])

    xlsx_path = tmp_path / "export.xlsx"
    write_xlsx(spec, xlsx_path)
    ws = load_workbook(xlsx_path).active
    assert [cell.value for cell in ws["A"]] == expected
    assert all(cell.data_type == "s" for cell in ws["A"])
    assert all(cell.value == -5 and cell.data_type == "n" for cell in ws["B"][1:])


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


def test_clean_json_preserves_literal_markup_and_schema_format() -> None:
    title = "``` <think>inside a JSON string</think> {Budget}"
    client, seen = _client({**_BUDGET, "title": title})
    settings = SimpleNamespace(
        ollama_base_url="http://127.0.0.1:11434/v1", ollama_model="fake", ollama_num_ctx=4096,
    )
    spec = asyncio.run(turn._fill(settings, "make me a budget sheet", Spec, lambda s: s, client))
    assert spec.title == title
    assert len(seen) == 1
    assert seen[0]["format"] == Spec.model_json_schema()
    assert "think" not in seen[0]


@pytest.mark.parametrize("sampler_failure", [True, False])
def test_wrapped_spreadsheet_reply(tmp_path: Path, flag_on: None, sampler_failure: bool) -> None:
    content = (
        f'<think>\n{{"ignore": true}}\n</think>\n```json\n{json.dumps(_BUDGET)}\n```\n'
        "Here is the budget.\n```python\npass\n```"
    )
    failure = httpx.Response(400, json={"error": "Failed to initialize samplers: std::exception"})
    client, seen = _client(failure, content) if sampler_failure else _client(content)

    prompt = "Make me a budget spreadsheet with rows for rent, food and travel and a total, and send it as an xlsx."
    reply = _run(tmp_path, prompt, client=client)

    assert "Saved Budget-v1.xlsx" in reply
    assert (tmp_path / "files" / "42" / "Budget-v1.xlsx").is_file()
    assert seen[0]["format"] == Spec.model_json_schema()
    if sampler_failure:
        original, fallback = seen
        assert "format" not in fallback
        assert fallback["think"] is False
        assert fallback["messages"][1:] == original["messages"][1:]
        prompt, schema = fallback["messages"][0]["content"].split("\n\nJSON schema (respond with JSON only): ")
        assert prompt == original["messages"][0]["content"]
        assert json.loads(schema) == original["format"]
    else:
        assert len(seen) == 1


def test_sampler_fallback_retries_invalid_spec_once_then_fails(tmp_path: Path, flag_on: None) -> None:
    invalid_budget = {**_BUDGET, "sheets": [{**_BUDGET["sheets"][0], "totals": ["Total"]}]}
    failure = httpx.Response(400, json={"error": "Failed to initialize samplers: std::exception"})
    client, seen = _client(failure, invalid_budget, invalid_budget)

    assert _run(tmp_path, "make me a budget sheet", client=client) == turn.FAILED
    original, fallback, correction = seen
    assert "format" in original
    assert all("format" not in request and request["think"] is False for request in (fallback, correction))
    assert correction["messages"][:2] == fallback["messages"]
    assert "cannot total 'Total'" in correction["messages"][-1]["content"]
    assert not (tmp_path / "files").exists()


@pytest.mark.parametrize("valid_retry", [False, True])
def test_budget_totals_repair_only_after_invalid_retry(
    tmp_path: Path, flag_on: None, valid_retry: bool
) -> None:
    malformed = {
        "title": "Budget Spreadsheet",
        "sheets": [{
            "name": "Budget",
            "columns": [
                {"name": "Category", "type": "text"},
                {"name": "Amount", "type": "currency"},
                {"name": "Formula", "type": "text", "formula": None},
            ],
            "rows": [["Rent", None, None], ["Food", None, None], ["Travel", None, None], ["Total", None, None]],
            "totals": ["Total"],
        }],
    }
    sheet = malformed["sheets"][0]
    corrected = {**malformed, "sheets": [{**sheet, "totals": ["Amount"], "rows": sheet["rows"][:-1]}]}
    client, seen = _client(malformed, corrected if valid_retry else malformed)

    reply = _run(
        tmp_path, "Make me a budget spreadsheet with rows for rent, food and travel and a total, and send it as an xlsx.",
        client=client,
    )

    assert "Saved Budget-Spreadsheet-v1.xlsx" in reply
    assert len(seen) == 2
    correction = seen[1]["messages"][-1]["content"]
    assert "cannot total 'Total'" in correction
    assert '["Amount"]' in correction and 'Omit it from "rows"' in correction
    ws = load_workbook(tmp_path / "files" / "42" / "Budget-Spreadsheet-v1.xlsx")["Budget"]
    # The repair only renames the totals target; it never deletes rows or columns.
    assert ws.max_column == 3
    assert [cell.value for cell in ws[1]] == ["Category", "Amount", "Formula"]
    if valid_retry:
        assert [cell.value for cell in ws["A"]] == ["Category", "Rent", "Food", "Travel", "Total"]
        assert ws["B5"].value == "=SUM(B2:B4)"
    else:
        assert [cell.value for cell in ws["A"]][:5] == ["Category", "Rent", "Food", "Travel", "Total"]
        print("REPAIRED", [[c.value for c in row] for row in ws.iter_rows()])


@pytest.mark.parametrize("rows", [["Insurance", None], [["Insurance"]], ["Insurance", [None]]])
def test_edit_add_rows_accepts_flat_scalars_and_retries_other_invalid_shapes(
    tmp_path: Path, flag_on: None, rows: list
) -> None:
    budget = {
        "title": "Budget",
        "sheets": [{
            "columns": [{"name": "Category"}, {"name": "Amount", "type": "currency"}],
            "rows": [["Rent", None]],
            "totals": ["Amount"],
        }],
    }
    client, seen = _client(
        budget,
        {"operations": [{"op": "add_rows", "rows": rows}]},
        {"operations": [{"op": "add_rows", "rows": [["Insurance", None]]}]},
    )
    _run(tmp_path, "Make me a budget spreadsheet", client=client)
    reply = _run(tmp_path, "Add a row for insurance to that budget spreadsheet.", client=client)

    assert "Saved Budget-v2.xlsx" in reply
    if rows == ["Insurance", None]:
        assert len(seen) == 2
    else:
        assert len(seen) == 3
        assert 'array of row arrays' in seen[-1]["messages"][-1]["content"]
    ws = load_workbook(tmp_path / "files" / "42" / "Budget-v2.xlsx").active
    assert ws["A3"].value == "Insurance" and ws["B3"].value is None and ws["B4"].value == "=SUM(B2:B3)"


_INSURANCE_ROWS = [["Insurance", None, None]]


@pytest.mark.parametrize("fields", [
    pytest.param({"values": _INSURANCE_ROWS, "rows": _INSURANCE_ROWS}, id="duplicate-rows"),
    pytest.param({"values": None, "rows": _INSURANCE_ROWS}, id="null-values"),
    pytest.param({"values": _INSURANCE_ROWS}, id="missing-rows"),
    pytest.param({"values": _INSURANCE_ROWS, "rows": []}, id="empty-rows"),
    pytest.param({"values": _INSURANCE_ROWS, "rows": None}, id="null-rows"),
])
def test_edit_add_rows_normalizes_values_after_sampler_fallback(
    tmp_path: Path, flag_on: None, fields: dict
) -> None:
    budget = {
        "title": "Budget",
        "sheets": [{
            "columns": [{"name": "Category"}, {"name": "Amount", "type": "currency"}, {"name": "Formula"}],
            "rows": [["Rent", None, None]],
        }],
    }
    edit = {"operations": [{
        "op": "add_rows", "name": "", "new_name": "", "type": "text", "formula": None, **fields,
    }]}
    failure = httpx.Response(400, json={"error": "Failed to initialize samplers: std::exception"})
    client, seen = _client(budget, failure, edit, edit)
    assert "Saved Budget-v1.xlsx" in _run(tmp_path, "Make me a budget spreadsheet", client=client)

    reply = _run(tmp_path, "Add a row for insurance to that budget spreadsheet.", client=client)

    assert "Saved Budget-v2.xlsx" in reply
    _, original, fallback = seen
    assert "format" in original and "format" not in fallback
    ws = load_workbook(tmp_path / "files" / "42" / "Budget-v2.xlsx").active
    assert list(ws.values) == [("Category", "Amount", "Formula"), ("Rent", None, None), tuple(_INSURANCE_ROWS[0])]


def test_edit_normalizes_null_lists_for_other_operations() -> None:
    output = '{"operations": [{"op": "add_column", "name": "Notes", "values": null, "rows": null}]}'

    edit = turn.Edit.model_validate_json(turn._wrap_edit_rows(output))

    assert edit.operations[0].values == edit.operations[0].rows == []


def test_json_inside_redacted_thinking_is_not_used() -> None:
    draft = '<redacted_thinking>{"title": "Draft"}</redacted_thinking>\n{"title": "Final"}'
    assert json.loads(turn._spreadsheet_json(draft)) == {"title": "Final"}
    only_draft = '<redacted_thinking>{"title": "Draft"}</redacted_thinking>'
    assert "Draft" not in turn._spreadsheet_json(only_draft)


@pytest.mark.parametrize("draft", [
    'Here is the JSON:\n<redacted_thinking>{"title": "Draft"}</redacted_thinking>\n{"title": "Final"}',
    '<redacted_thinking>{"title": "Draft"}\n{"title": "Final"}',
])
def test_reasoning_draft_after_preamble_or_unclosed_tag_is_not_used(draft: str) -> None:
    assert "Draft" not in turn._spreadsheet_json(draft)


def test_totals_repair_skips_a_totals_row_that_has_values() -> None:
    spec = {"title": "B", "sheets": [{"name": "B", "columns": [{"name": "Category", "type": "text"}, {"name": "Amount", "type": "currency"}],
            "rows": [["Rent", 20], ["Total", 20]], "totals": ["Total"]}]}
    assert turn._repair_spec_totals(json.dumps(spec)) is None
    spec["sheets"][0]["rows"] = [["Rent", 20], ["Total", None]]
    assert json.loads(turn._repair_spec_totals(json.dumps(spec)))["sheets"][0]["totals"] == ["Amount"]


def test_conflicting_add_rows_values_are_not_dropped() -> None:
    payload = json.dumps({"operations": [{"op": "add_rows", "rows": [["Food", 4]], "values": [["Insurance", 3]]}]})
    assert json.loads(turn._wrap_edit_rows(payload)) == json.loads(payload)


def test_it_department_request_is_not_treated_as_missing_source(tmp_path: Path, flag_on: None) -> None:
    assert not turn._REFERS_BACK.search("Make a spreadsheet with IT expenses")
    assert turn._REFERS_BACK.search("Make a spreadsheet of it.")


def test_make_spreadsheet_of_it_asks_for_data(tmp_path: Path, flag_on: None) -> None:
    client, seen = _client()
    reply = _run(tmp_path, "Make a spreadsheet of it.", client=client)
    assert "What should go in the spreadsheet?" in reply
    assert "columns and rows" in reply
    assert not seen and not (tmp_path / "files").exists()


@pytest.mark.parametrize(("prompt", "quoted"), [
    ("Make a spreadsheet of it.", "Rent 1500"),
    ("Make a spreadsheet of it\nRent 1500", None),
    ("Make a spreadsheet of it: Rent 1500", None),
    ("Make a spreadsheet of it, Rent 1500", None),
    ("Make a budget spreadsheet and send it as an xlsx.", None),
])
def test_create_guard_allows_source_text_and_delivery_pronouns(
    tmp_path: Path, flag_on: None, prompt: str, quoted: str | None
) -> None:
    client, seen = _client(_BUDGET)
    assert "Saved Budget-v1.xlsx" in _run(tmp_path, prompt, reply_target_text=quoted, client=client)
    assert len(seen) == 1
    if quoted:
        assert quoted in seen[0]["messages"][-1]["content"]


@pytest.mark.parametrize(("status", "error"), [(400, "model not supported"), (500, "sampler failed")])
def test_unrelated_http_errors_raise(status: int, error: str) -> None:
    client, seen = _client(httpx.Response(status, json={"error": error}))
    settings = SimpleNamespace(
        ollama_base_url="http://127.0.0.1:11434/v1", ollama_model="fake", ollama_num_ctx=4096,
    )
    with pytest.raises(httpx.HTTPStatusError) as exc:
        asyncio.run(turn._fill(settings, "make me a budget sheet", Spec, lambda s: s, client))
    assert exc.value.response.status_code == status
    assert len(seen) == 1


def test_csv_write_failure_leaves_no_new_files(
    tmp_path: Path, flag_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "files" / "42"
    observed = []

    def fail_csv(sheet, path: Path) -> None:
        observed.append((path.parent.parent, stat.S_IMODE(path.parent.stat().st_mode),
                         (path.parent / "Budget-v1.xlsx").is_file(), (folder / "Budget-v1.xlsx").exists()))
        path.write_text("partial csv", encoding="utf-8")
        raise OSError("CSV write failed")

    monkeypatch.setattr(turn, "write_csv", fail_csv)
    client, _ = _client(_BUDGET)
    assert _run(tmp_path, "make me a budget sheet as csv", client=client) == turn.FAILED
    assert observed == [(folder, 0o700, True, False)]
    assert list(folder.iterdir()) == []


@pytest.mark.parametrize(("method", "failed_file"), [("rename", "Budget-v2.csv"), ("replace", "state.json")])
def test_publish_failure_rolls_back_new_version_and_preserves_state(
    tmp_path: Path, flag_on: None, monkeypatch: pytest.MonkeyPatch, method: str, failed_file: str
) -> None:
    folder = tmp_path / "files" / "42"
    request = "make me a budget sheet as csv"
    client, seen = _client(_BUDGET, _BUDGET, _BUDGET)
    _run(tmp_path, request, client=client, source_message_id="1")
    original = {path.name: path.read_bytes() for path in folder.iterdir()}
    move = getattr(Path, method)
    xlsx_published = []

    def fail_publish(path: Path, target: Path) -> Path:
        if target == folder / failed_file:
            xlsx_published.append((folder / "Budget-v2.xlsx").exists())
            raise OSError("publish failed")
        return move(path, target)

    async def fake_send(chat_id: str, path: Path) -> bool:
        pytest.fail("Delivery started before the version was committed")

    with monkeypatch.context() as patch:
        patch.setattr(Path, method, fail_publish)
        patch.setattr(turn, "send_telegram_file", fake_send)
        assert _run(tmp_path, request, client=client, source_message_id="2", channel="telegram") == turn.FAILED
    assert xlsx_published == [True]
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == original

    reply = _run(tmp_path, request, client=client, source_message_id="2")
    assert "Budget-v2.xlsx" in reply
    assert _run(tmp_path, request, client=client, source_message_id="2") == reply
    assert len(seen) == 3 and not list(folder.glob("*v3*"))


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


def test_delivery_state_write_failure_does_not_create_another_version(
    tmp_path: Path, flag_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "files" / "42"
    state_path = folder / "state.json"
    replace = Path.replace

    def fail_replace(path: Path, target: Path) -> Path:
        if target == state_path:
            raise OSError("delivery state write failed")
        return replace(path, target)

    async def fake_send(chat_id: str, path: Path) -> bool:
        record = json.loads(state_path.read_text())["turns"]["9"]
        assert record["files"] == [path.name] == ["Budget-v1.xlsx"]
        assert path.is_file()
        monkeypatch.setattr(Path, "replace", fail_replace)
        return True

    monkeypatch.setattr(turn, "send_telegram_file", fake_send)
    client, seen = _client(_BUDGET)
    kwargs = {"client": client, "channel": "telegram", "source_message_id": "9"}
    for _ in range(2):
        assert "Sent Budget-v1.xlsx" in _run(tmp_path, "make me a budget sheet", **kwargs)
    assert len(seen) == 1
    assert {path.name for path in folder.iterdir()} == {"Budget-v1.xlsx", "state.json"}


def test_telegram_partial_delivery_retries_only_failed_files(
    tmp_path: Path, flag_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "files" / "42" / "state.json"
    workbook, first_csv, second_csv = "Budget-v1.xlsx", "Budget-v1-1.csv", "Budget-v1-2.csv"
    uploads = []

    async def fake_send(chat_id: str, path: Path) -> bool:
        delivered = json.loads(state_path.read_text())["turns"]["9"].get("delivered_files", [])
        if path.name == first_csv:
            assert workbook in delivered
        uploads.append(path.name)
        return path.name != first_csv or uploads.count(first_csv) == 2

    monkeypatch.setattr(turn, "send_telegram_file", fake_send)
    first_sheet = _BUDGET["sheets"][0]
    client, seen = _client({**_BUDGET, "sheets": [first_sheet, {**first_sheet, "name": "Next Month"}]})
    kwargs = {"client": client, "channel": "telegram", "source_message_id": "9"}
    request = "make me a budget sheet as csv"
    assert "failed" in _run(tmp_path, request, **kwargs)
    record = json.loads(state_path.read_text())["turns"]["9"]
    assert record["delivered_files"] == [workbook, second_csv]

    reply = _run(tmp_path, request, **kwargs)
    assert f"Sent {workbook}, {first_csv}, {second_csv}" in reply
    assert _run(tmp_path, request, **kwargs) == reply
    assert uploads == [workbook, first_csv, second_csv, first_csv]
    assert len(seen) == 1


def test_telegram_retry_recognizes_legacy_sent_record(
    tmp_path: Path, flag_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "files" / "42"
    folder.mkdir(parents=True)
    record = {"summary": "I made the spreadsheet.", "files": ["Budget-v1.xlsx", "Budget-v1.csv"], "sent": True}
    (folder / "state.json").write_text(json.dumps({"turns": {"9": record}}), encoding="utf-8")

    async def fake_send(chat_id: str, path: Path) -> bool:
        pytest.fail("A previously sent file was retried")

    monkeypatch.setattr(turn, "send_telegram_file", fake_send)
    reply = _run(tmp_path, "make me a budget sheet as csv", channel="telegram", source_message_id="9")
    assert reply == "I made the spreadsheet. Sent Budget-v1.xlsx, Budget-v1.csv."


def test_edit_without_a_sheet_falls_through(tmp_path: Path, flag_on: None) -> None:
    assert _run(tmp_path, "add totals") is None


@pytest.mark.parametrize(
    "outcome", ["save", "cancel", "collision", "expired", "missing-directory", "not-a-directory"],
)
def test_hea732_local_budget_requires_one_verified_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag_on: None, outcome: str,
) -> None:
    import re

    from hearth_nb.app import HearthSettings, chat

    home = tmp_path / "home"
    documents = home / "Documents"
    home.mkdir()
    if outcome == "not-a-directory":
        documents.touch()
    elif outcome != "missing-directory":
        documents.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    data = tmp_path / "data"
    settings = HearthSettings(
        ollama_base_url="http://127.0.0.1:1/v1", ollama_model="synthetic",
        ollama_num_ctx=4096, ollama_api_key="", ollama_keep_alive="0",
        ollama_preload_on_startup=False, ollama_reasoning_effort=None,
        data_dir=data, intent_router_mode="off", tracing_enabled=False,
    )
    deliveries: list[str] = []
    staged: list[Path] = []
    message_id = 0

    def record_write(spec: Spec, path: Path) -> None:
        assert not path.is_relative_to(documents)
        staged.append(path)
        write_xlsx(spec, path)

    monkeypatch.setattr(turn, "write_xlsx", record_write)

    def say(message: str, *, sender: str = "42", room: str = "42", verified: bool = True) -> str:
        nonlocal message_id
        message_id += 1
        return asyncio.run(chat(
            message, settings=settings, chat_id=room, user_id=sender,
            trace_channel="telegram", prefetch_eligible=verified,
            source_message_id=str(message_id), channel_deliveries=deliveries,
        ))

    def assert_no_spreadsheet_state() -> None:
        assert not (data / "files").exists()
        assert not list(home.rglob("*.xlsx"))
        assert not list(tmp_path.rglob(".spreadsheet-*"))
        assert not staged
        assert not deliveries

    request = "Make a budget XLSX and save it locally: Rent $1200, Groceries $85.50"
    preview = say(request)
    destination = documents / "Budget.xlsx"
    assert destination.as_posix() in preview
    token = re.search(r"confirm spreadsheet ([0-9a-f]+)", preview)
    assert token
    confirmation = token[0]
    assert_no_spreadsheet_state()

    if outcome in {"missing-directory", "not-a-directory"}:
        assert "if the Documents folder exists" in preview
        assert "The Documents folder must already exist" in say(confirmation)
        assert "does not match" in say(confirmation)
        assert_no_spreadsheet_state()
        if outcome == "not-a-directory":
            assert documents.is_file()
        else:
            assert not documents.exists()
        return

    if outcome == "save":
        wrong_preview = say(confirmation + "0")
        assert "does not match" in wrong_preview
        assert_no_spreadsheet_state()
        wrong_sender = say(confirmation, sender="43", verified=False)
        assert "verified private Telegram" in wrong_sender
        assert_no_spreadsheet_state()
        wrong_chat = say(confirmation, sender="43", room="43")
        assert "does not match" in wrong_chat
        assert_no_spreadsheet_state()
    elif outcome in {"cancel", "expired"}:
        if outcome == "cancel":
            cancelled = say(confirmation.replace("confirm", "cancel", 1))
            assert "Cancelled" in cancelled
        else:
            expired_at = turn._LOCAL_PENDING[data, "42", "42"].expires_at
            monkeypatch.setattr(turn, "time", SimpleNamespace(monotonic=lambda: expired_at))
        assert_no_spreadsheet_state()
        assert "does not match" in say(confirmation)
        assert_no_spreadsheet_state()
        return
    else:
        destination.write_bytes(b"existing file")

    reply = say(confirmation)
    assert destination.as_posix() in reply
    if outcome == "collision":
        assert "already exists" in reply
        assert destination.read_bytes() == b"existing file"
    else:
        assert "Saved" in reply
        workbook = load_workbook(destination)
        try:
            ws = workbook.active
            assert list(ws.values) == [
                ("Item", "Amount"), ("Rent", 1200), ("Groceries", 85.5), ("Total", "=SUM(B2:B3)"),
            ]
            assert ws["B2"].data_type == ws["B3"].data_type == "n"
            assert ws["B2"].number_format == ws["B3"].number_format == '"$"#,##0.00'
        finally:
            workbook.close()

    original = destination.read_bytes()
    assert "does not match" in say(confirmation)
    assert destination.read_bytes() == original
    assert list(documents.iterdir()) == [destination]
    assert len(staged) == 1
    assert not staged[0].parent.exists()
    assert not (data / "files").exists()
    assert not deliveries
