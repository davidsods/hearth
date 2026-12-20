"""Verify literal reasoning-tag strings in valid JSON arrays stay inert."""

import json

import pytest
from openpyxl import load_workbook

from hearth_nb import spreadsheet_make_turn as turn
from test_hea264_spreadsheet_json_hardening import _DRAFT, _FINAL, _client, _run, flag_on


@pytest.mark.parametrize("content", [
    f'<think>["</think>"] {_DRAFT} ["<think>"] </think>\n{json.dumps(_FINAL)}',
    f'<think>[["</think>"], "<redacted_thinking>"] {_DRAFT}</think>\n{json.dumps(_FINAL)}',
    f'{json.dumps(_FINAL)}\n["</think>", ["</redacted_thinking>"]]',
    f'{_DRAFT}\n<think>notes</redacted_thinking>{json.dumps(_FINAL)}\n["</think>"]',
])
def test_array_tag_text_does_not_change_reasoning_boundaries(content):
    assert json.loads(turn._spreadsheet_json(content)) == _FINAL


def test_model_reasoning_array_never_promotes_draft_to_workbook(tmp_path, flag_on):
    content = f'<think>["</think>"] {_DRAFT} ["<think>"] </think>\n{json.dumps(_FINAL)}'
    client, seen = _client(content)

    reply = _run(tmp_path, "Make a test spreadsheet with one line for Rent", client=client)

    assert "Saved Final-v1.xlsx" in reply
    assert len(seen) == 1
    workbook = load_workbook(tmp_path / "files" / "42" / "Final-v1.xlsx")
    assert list(workbook.active.values) == [("Item",), ("Rent",)]
    assert not list((tmp_path / "files" / "42").glob("Draft*"))
