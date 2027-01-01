"""Focused coverage for saving a browser table after approval."""

from test_hea759_spreadsheet_approval import check_preview_approval_saves_only_the_requesters_complete_table


def test_preview_approval_saves_only_the_requesters_complete_table(tmp_path, monkeypatch):
    check_preview_approval_saves_only_the_requesters_complete_table(tmp_path, monkeypatch)
