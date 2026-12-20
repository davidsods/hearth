"""HEA-264: spreadsheet JSON parse hardening (HEA-113 follow-ups), synthetic data only."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from openpyxl import load_workbook

from hearth_nb import spreadsheet_make_turn as turn

_FINAL = {"title": "Final", "sheets": [{"name": "S", "columns": [{"name": "Item"}], "rows": [["Rent"]]}]}
_DRAFT = '{"title": "Draft"}'
_FENCE = "@FENCE@"


# --- 1. drafts before a stray closing reasoning tag or inside nested reasoning tags ---

@pytest.mark.parametrize("content", [
    f'{_DRAFT}\n</redacted_thinking>\n{json.dumps(_FINAL)}',
    f'{_DRAFT}</think>{json.dumps(_FINAL)}',
    f'{_DRAFT}\n</think>\n{_FENCE}json\n{json.dumps(_FINAL)}\n{_FENCE}',
    f'<think><think>notes</think>{_DRAFT}</think>\n{json.dumps(_FINAL)}',
    f'<think>\n<redacted_thinking>notes</redacted_thinking>\n{_DRAFT}\n</think>\n{json.dumps(_FINAL)}',
    f'<redacted_thinking><redacted_thinking>{_DRAFT}</redacted_thinking></redacted_thinking>\n{json.dumps(_FINAL)}',
    f'<THINK>outer <think>inner</think> {_DRAFT} </THINK>\n{json.dumps(_FINAL)}',
])
def test_draft_before_stray_close_or_in_nested_reasoning_is_not_used(content: str) -> None:
    assert json.loads(turn._spreadsheet_json(content.replace(_FENCE, "```"))) == _FINAL


@pytest.mark.parametrize("content", [
    f'{_DRAFT}\n</redacted_thinking>',
    f'{_DRAFT}</think>\n',
    f'<think><think>notes</think>{_DRAFT}</think>',
    f'<think>outer <think>{_DRAFT}</think>',
])
def test_only_a_reasoning_draft_yields_no_json(content: str) -> None:
    assert "Draft" not in turn._spreadsheet_json(content)


@pytest.mark.parametrize("content", [
    json.dumps(_FINAL),
    f'{_FENCE}json\n{json.dumps(_FINAL)}\n{_FENCE}',
    f'<think>{_DRAFT}</think>\n{_FENCE}json\n{json.dumps(_FINAL)}\n{_FENCE}',
    f'<redacted_thinking>{_DRAFT}</redacted_thinking>\n{json.dumps(_FINAL)}',
    '{"title": "Final </think> <think>x</think>", "sheets": []}',
    '{"title": "``` <think>inside a JSON string</think>", "sheets": []}\ntrailing text',
])
def test_existing_unwrapping_and_markup_inside_strings_still_work(content: str) -> None:
    title = json.loads(turn._spreadsheet_json(content.replace(_FENCE, "```")))["title"]
    assert title != "Draft" and "</think>" in title or title == "Final"


def test_final_object_followed_by_prose_without_reasoning_close_is_kept() -> None:
    content = f'{json.dumps(_FINAL)}\nHope this helps: {{not json'
    assert json.loads(turn._spreadsheet_json(content)) == _FINAL


# --- 2. totals repair recognises a "Grand Total" row ---

def _spec(rows: list) -> dict:
    return {"title": "B", "sheets": [{
        "name": "B",
        "columns": [{"name": "Category", "type": "text"}, {"name": "Amount", "type": "currency"}],
        "rows": rows,
        "totals": ["Total"],
    }]}


@pytest.mark.parametrize("label", ["Grand Total", "grand total", " GRAND  TOTAL ", "Grand Total:", "Grand Totals"])
def test_totals_repair_skips_a_grand_total_row_that_has_values(label: str) -> None:
    assert turn._repair_spec_totals(json.dumps(_spec([["Rent", 20], [label, 20]]))) is None


@pytest.mark.parametrize("label", ["Total", "Totals", "Grand Total"])
def test_totals_repair_still_runs_for_blank_total_placeholders(label: str) -> None:
    repaired = turn._repair_spec_totals(json.dumps(_spec([["Rent", 20], [label, None]])))
    assert json.loads(repaired)["sheets"][0]["totals"] == ["Amount"]


def test_totals_repair_ignores_rows_that_merely_mention_total() -> None:
    repaired = turn._repair_spec_totals(json.dumps(_spec([["Total renovation cost", 20]])))
    assert json.loads(repaired)["sheets"][0]["totals"] == ["Amount"]


# --- 3. flat add_rows replies keep conflicting scalar values ---

def _edit(**fields: object) -> str:
    return json.dumps({"operations": [{"op": "add_rows", **fields}]})


def test_flat_add_rows_with_conflicting_scalar_values_fails_validation() -> None:
    out = turn._wrap_edit_rows(_edit(rows=["Insurance", None], values=["Food", 4]))
    assert json.loads(out)["operations"][0]["values"] == ["Food", 4]
    with pytest.raises(ValueError):
        turn.Edit.model_validate_json(out)


@pytest.mark.parametrize("fields", [
    {"rows": ["Insurance", None]},
    {"rows": ["Insurance", None], "values": []},
    {"rows": ["Insurance", None], "values": None},
    {"rows": ["Insurance", None], "values": ["Insurance", None]},
])
def test_flat_add_rows_without_conflict_is_wrapped(fields: dict) -> None:
    edit = turn.Edit.model_validate_json(turn._wrap_edit_rows(_edit(**fields)))
    assert edit.operations[0].rows == [["Insurance", None]]


def _client(*replies: object) -> tuple[httpx.AsyncClient, list[dict]]:
    seen: list[dict] = []
    queue = list(replies)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        reply = queue.pop(0)
        return httpx.Response(200, json={"message": {"content": reply if isinstance(reply, str) else json.dumps(reply)}})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


def _run(tmp_path: Path, text: str, **kwargs: object) -> str | None:
    settings = SimpleNamespace(
        data_dir=tmp_path, ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="fake", ollama_num_ctx=4096,
    )
    hook = SimpleNamespace(record_deterministic_tool=lambda *a, **k: None)
    return asyncio.run(turn.try_make_spreadsheet_turn(
        text, settings=settings, chat_id="42", state=SimpleNamespace(tool_results=[]), tracing_hook=hook, **kwargs
    ))


@pytest.fixture
def flag_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(turn.FLAG, "1")


_BUDGET = {
    "title": "Budget",
    "sheets": [{"columns": [{"name": "Category"}, {"name": "Amount", "type": "currency"}], "rows": [["Rent", 20]]}],
}


def test_conflicting_flat_values_are_retried_not_dropped(tmp_path: Path, flag_on: None) -> None:
    conflict = {"operations": [{"op": "add_rows", "rows": ["Insurance", None], "values": ["Food", 4]}]}
    fixed = {"operations": [{"op": "add_rows", "rows": [["Insurance", 4]]}]}
    client, seen = _client(_BUDGET, conflict, fixed)
    assert "Saved Budget-v1.xlsx" in _run(tmp_path, "Make me a budget spreadsheet", client=client)
    reply = _run(tmp_path, "Add a row for insurance to that budget spreadsheet.", client=client)
    assert "Saved Budget-v2.xlsx" in reply
    assert len(seen) == 3
    ws = load_workbook(tmp_path / "files" / "42" / "Budget-v2.xlsx").active
    assert list(ws.values)[2] == ("Insurance", 4)


# --- 4. lowercase "with it ..." phrases are not references to earlier data ---

@pytest.mark.parametrize("text", [
    "Make a spreadsheet with it support expenses",
    "Make a spreadsheet with it laid out by month",
    "Make a budget spreadsheet with it equipment costs",
    "Make a spreadsheet with IT expenses",
])
def test_lowercase_with_it_phrases_are_not_references(text: str) -> None:
    assert not turn._REFERS_BACK.search(text)


@pytest.mark.parametrize("text", [
    "Make a spreadsheet with it",
    "Make a spreadsheet with it.",
    "Make a spreadsheet with it please",
    "Make a spreadsheet of it.",
    "Turn it into a spreadsheet",
    "Make a spreadsheet from this",
])
def test_real_references_still_match(text: str) -> None:
    assert turn._REFERS_BACK.search(text)


@pytest.mark.parametrize("text", [
    "Make a spreadsheet with it support expenses: laptops 900, licenses 300",
    "Make a spreadsheet with it laid out by month: Rent 1500 in January",
])
def test_with_it_phrase_requests_build_the_sheet(tmp_path: Path, flag_on: None, text: str) -> None:
    client, seen = _client(_FINAL)
    reply = _run(tmp_path, text, client=client)
    assert "What should go in the spreadsheet?" not in reply
    assert "Saved Final-v1.xlsx" in reply
    assert len(seen) == 1


def test_with_it_at_end_still_asks_for_data(tmp_path: Path, flag_on: None) -> None:
    client, seen = _client()
    reply = _run(tmp_path, "Make a spreadsheet with it", client=client)
    assert "What should go in the spreadsheet?" in reply
    assert not seen


# --- review round 1 follow-ups ---

_F = json.dumps(_FINAL)


@pytest.mark.parametrize("content", [
    f'{_DRAFT}\nNotes: {{estimate}}\n</redacted_thinking>\n{_F}',
    f'{_DRAFT}\n{{"title": "Draft2"}}\n</think>\n{_F}',
    f'<think>{{"title":"literal <think>"}}</think>\n{_F}',
    f'<think>{{"title":"literal </think>"}}</think>\n{_F}',
])
def test_review_drafts_hidden_by_braces_or_tags_in_strings_are_skipped(content: str) -> None:
    assert json.loads(turn._spreadsheet_json(content)) == _FINAL


def test_final_object_followed_by_a_matched_reasoning_block_is_kept() -> None:
    assert json.loads(turn._spreadsheet_json(f'{_F}\n<think>notes</think>')) == _FINAL


def test_grand_total_label_in_a_later_cell_is_recognised() -> None:
    assert turn._repair_spec_totals(json.dumps(_spec([["Rent", 20], [None, "Grand Total", 20]]))) is None
    repaired = turn._repair_spec_totals(json.dumps(_spec([["Rent", 20], [None, "Grand Total", None]])))
    assert json.loads(repaired)["sheets"][0]["totals"] == ["Amount"]


def test_boolean_and_number_scalar_values_are_conflicts() -> None:
    out = turn._wrap_edit_rows(_edit(rows=["Paid", True], values=["Paid", 1]))
    assert json.loads(out)["operations"][0]["values"] == ["Paid", 1]
    with pytest.raises(ValueError):
        turn.Edit.model_validate_json(out)
    same = turn.Edit.model_validate_json(turn._wrap_edit_rows(_edit(rows=["Paid", True], values=["Paid", True])))
    assert same.operations[0].rows == [["Paid", True]]


@pytest.mark.parametrize("text", [
    "Make a spreadsheet with it, please",
    "Make a spreadsheet with it. Use one tab per month.",
])
def test_with_it_at_sentence_boundary_still_refers_back(text: str) -> None:
    assert turn._REFERS_BACK.search(text)


# --- review round 2 follow-ups ---


@pytest.mark.parametrize("content", [
    f'<think>Use {{category}}. {{"title":"literal <think>"}}</think>\n{_F}',
    f'{_DRAFT} <think>notes</redacted_thinking> {_F}',
    f'<think>Use {{category}}. {_DRAFT}</think>\n{_F}',
])
def test_review_braces_in_prose_and_mismatched_closing_tags(content: str) -> None:
    assert json.loads(turn._spreadsheet_json(content)) == _FINAL


def test_grand_total_label_after_a_grouping_column_is_recognised() -> None:
    spec = {"title": "B", "sheets": [{
        "name": "B",
        "columns": [{"name": "Year"}, {"name": "Category", "type": "text"}, {"name": "Amount", "type": "currency"}],
        "rows": [["2026", "Rent", 20], ["2026", "Grand Total", 20]],
        "totals": ["Total"],
    }]}
    assert turn._repair_spec_totals(json.dumps(spec)) is None


def test_with_it_before_semicolon_still_refers_back() -> None:
    assert turn._REFERS_BACK.search("Make a spreadsheet with it; use one tab per month.")


# --- Architecture-approved fixes for review round 3 (#2 and #3) ---

_D2 = '{"title": "Draft2"}'


def test_draft_inside_still_open_nested_block_after_mismatched_close_is_not_used() -> None:
    content = f'{_DRAFT}<think><redacted_thinking>notes</think>{_D2}'
    out = turn._spreadsheet_json(content)
    assert "Draft" not in out


def test_final_after_nested_blocks_close_is_used() -> None:
    content = f'{_DRAFT}<think><redacted_thinking>notes</think>{_D2}</redacted_thinking></think>{_F}'
    assert json.loads(turn._spreadsheet_json(content)) == _FINAL


def test_final_after_nested_blocks_closed_out_of_order_is_not_guessed() -> None:
    content = f'{_DRAFT}<think><redacted_thinking>notes</think>{_D2}</think></redacted_thinking>{_F}'
    assert "Draft" not in turn._spreadsheet_json(content)


def _grouped_spec(total_row: list) -> dict:
    return {"title": "B", "sheets": [{
        "name": "B",
        "columns": [{"name": "Period"}, {"name": "Category", "type": "text"}, {"name": "Amount", "type": "currency"}],
        "rows": [["FY26", "Rent", 20], total_row],
        "totals": ["Total"],
    }]}


@pytest.mark.parametrize("blank", [None, "", "  "])
def test_grand_total_row_with_only_grouping_labels_is_not_populated(blank: object) -> None:
    repaired = turn._repair_spec_totals(json.dumps(_grouped_spec(["FY26", "Grand Total", blank])))
    assert json.loads(repaired)["sheets"][0]["totals"] == ["Amount"]


def test_grand_total_row_with_grouping_label_and_numeric_value_is_populated() -> None:
    assert turn._repair_spec_totals(json.dumps(_grouped_spec(["FY26", "Grand Total", 20]))) is None


# --- HEA-388: distinguish courtesy punctuation from supplied spreadsheet data ---


@pytest.mark.parametrize("text", [
    "Make a spreadsheet with it as the only data source",
    "Make a spreadsheet with it, please",
    "Make a spreadsheet with it as the only data source, thanks!",
    "Could you make a spreadsheet with it, thank you.",
])
def test_missing_source_asks_before_calling_model(tmp_path: Path, flag_on: None, text: str) -> None:
    client, seen = _client(_FINAL)
    reply = _run(tmp_path, text, client=client)
    assert "What should go in the spreadsheet?" in reply
    assert not seen
    assert not list(tmp_path.rglob("*.xlsx"))


@pytest.mark.parametrize("text", [
    "Make a spreadsheet with it support costs",
    "Make a spreadsheet with it as the only data source: Rent 20, Food 10",
    "Make a spreadsheet with it, Rent and Food, please",
    "Make a spreadsheet with it as the only data source\nRent 20",
    "Make a spreadsheet with item names, please",
])
def test_existing_data_or_non_references_still_reach_model(tmp_path: Path, flag_on: None, text: str) -> None:
    client, seen = _client(_FINAL)
    reply = _run(tmp_path, text, client=client)
    assert "Saved Final-v1.xlsx" in reply
    assert len(seen) == 1


def test_quoted_message_satisfies_source_reference(tmp_path: Path, flag_on: None) -> None:
    client, seen = _client(_FINAL)
    reply = _run(
        tmp_path, "Make a spreadsheet with it as the only data source, please",
        reply_target_text="Rent 20", client=client,
    )
    assert "Saved Final-v1.xlsx" in reply
    assert len(seen) == 1 and "Quoted message:\nRent 20" in json.dumps(seen[0]).replace("\\n", "\n")
