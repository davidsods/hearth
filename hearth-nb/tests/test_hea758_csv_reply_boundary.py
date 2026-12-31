"""CSV shown in chat must stay out of the next model request."""

import asyncio
import json

from hearth_nb.app import chat, load_settings
from hearth_nb.browser.backend import reset_browser_backend_for_tests, set_browser_backend_for_tests
from hearth_nb_dev.eval.browser_fixture import TABLE_URL, table_csv_browser
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer


def test_csv_reply_is_not_replayed_and_refusals_do_not_open_the_browser(tmp_path, monkeypatch):
    fake = FakeOllamaServer(model_name="llama3.2")
    provider, _ = fake.start()
    fake.state.set_chat_script(ChatScript(replies=[{"content": "Ordinary answer."}]))
    for key, value in {
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "HEARTH_DATA_DIR": str(tmp_path / "data"),
        "HEARTH_HEARTH_DB": str(tmp_path / "hearth.db"),
        "HEARTH_OLLAMA_BASE_URL": provider,
        "HEARTH_OLLAMA_MODEL": "llama3.2",
        "HEARTH_INTENT_ROUTER": "deterministic",
        "HEARTH_NB_BROWSER_ENABLED": "1",
        "HEARTH_NB_BROWSER_ACTIONS_ENABLED": "0",
        "HEARTH_NB_THREAD_HISTORY_ENABLED": "1",
        "HEARTH_NB_URL_PREFETCH_ENABLED": "0",
    }.items():
        monkeypatch.setenv(key, value)

    flag = "HEARTH_NB_BROWSER_TABLE_CSV_ENABLED"
    marker = "CSV_HISTORY_758"
    request = f"Use the browser to show the table at {TABLE_URL} as CSV"
    monkeypatch.delenv(flag, raising=False)
    browser, events = table_csv_browser([["Notes"], [marker]])
    set_browser_backend_for_tests(browser)

    async def exercise():
        settings = load_settings()
        assert settings.thread_history_enabled
        chat_id = "synthetic-csv"
        ordinary_question = "What is the color of a banana?"
        assert await chat(ordinary_question, settings=settings, chat_id=chat_id) == "Ordinary answer."
        assert "disabled" in await chat(request, settings=settings, chat_id=chat_id)
        assert not events

        monkeypatch.setenv(flag, "1")
        denied = request.replace(TABLE_URL, "https://user:pass@table-fixture.example.com/")
        assert "couldn't open" in await chat(denied, settings=settings, chat_id=chat_id)
        assert not events

        assert marker in await chat(request, settings=settings, chat_id=chat_id)
        followup = "What is the color of an orange?"
        assert await chat(followup, settings=settings, chat_id=chat_id) == "Ordinary answer."
        body = next(
            payload for payload in reversed(fake.state.chat_requests)
            if followup in json.dumps(payload)
        )
        assert ordinary_question in json.dumps(body)
        assert marker not in json.dumps(body)

    try:
        asyncio.run(exercise())
    finally:
        reset_browser_backend_for_tests()
        fake.stop()
