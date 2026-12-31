"""CSV chat requests must honor browser access restrictions."""

import asyncio
from unittest.mock import AsyncMock

from hearth_nb.app import chat, load_settings
from hearth_nb.browser.flags import browser_disabled_message
from hearth_nb.browser.runtime import SIGNED_IN_OWNER_ONLY
from hearth_nb_dev.eval.browser_fixture import TABLE_URL


def test_csv_request_refuses_disabled_and_signed_in_browsers(tmp_path, monkeypatch):
    for key, value in {
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "HEARTH_DATA_DIR": str(tmp_path / "data"),
        "HEARTH_HEARTH_DB": str(tmp_path / "hearth.db"),
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:11434/v1",
        "HEARTH_OLLAMA_MODEL": "llama3.2",
        "HEARTH_INTENT_ROUTER": "deterministic",
        "HEARTH_NB_BROWSER_TABLE_CSV_ENABLED": "1",
        "HEARTH_NB_URL_PREFETCH_ENABLED": "0",
        "HEARTH_WEB_RESEARCH_ENABLED": "0",
    }.items():
        monkeypatch.setenv(key, value)

    acquire_browser = AsyncMock(side_effect=AssertionError("CSV refusal acquired a browser"))
    monkeypatch.setattr(
        "hearth_nb.turn.handlers.browser_table_csv.get_browser_backend", acquire_browser
    )
    request = f"Use the browser to show the table at {TABLE_URL} as CSV"

    async def exercise():
        monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "0")
        assert await chat(request, settings=load_settings()) == browser_disabled_message()

        monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
        monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
        monkeypatch.setenv("HEARTH_NB_BROWSER_SIGNED_IN_PROFILE_ENABLED", "1")
        settings = load_settings()
        assert await chat(request, settings=settings) == (
            "Browser table CSV export is unavailable in the signed-in browser."
        )
        assert await chat(request, settings=settings, trace_channel="synthetic") == SIGNED_IN_OWNER_ONLY

    asyncio.run(exercise())
    acquire_browser.assert_not_awaited()
