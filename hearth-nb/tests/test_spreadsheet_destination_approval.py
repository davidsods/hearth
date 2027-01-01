import asyncio

from hearth_nb_dev.eval.agent_entry import block_non_loopback_connects, run_spreadsheet_save_fixture


def test_hea801_telegram_workbook_requires_approval_for_exact_destination(tmp_path):
    request = "Make a trip budget XLSX and save it in Documents: Rail $48.50, Hotel $125"
    with block_non_loopback_connects():
        asyncio.run(run_spreadsheet_save_fixture(tmp_path, request))
