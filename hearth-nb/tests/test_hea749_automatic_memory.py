"""Cover unsuccessful automatic saves through the local chat entry point."""

import asyncio
import sqlite3

import httpx

from hearth_nb.app import HearthSettings, chat
from hearth_nb.document_memory import HearthDbStore, hearth_db_store


def test_automatic_memory_receipt_requires_a_new_row(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "hearth.db"))
    monkeypatch.setenv("HEARTH_NB_MEMORY_LEARN_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_AUTOMATIC_MEMORY_SAVE_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_EXPLICIT_WEB_SEARCH_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_CURRENT_QUESTION_SEARCH_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_RESEARCH_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_THREAD_HISTORY_ENABLED", "0")

    async def ollama(_transport, request):
        assert request.url.host == "127.0.0.1"
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=(
                'data: {"choices": [{"index": 0, "finish_reason": "stop", '
                '"delta": {"role": "assistant", "content": "Thanks for telling me."}}]}\n\n'
                "data: [DONE]\n\n"
            ),
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", ollama)
    settings = HearthSettings(
        data_dir=tmp_path, ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="synthetic", ollama_api_key="synthetic", ollama_preload_on_startup=False,
        ollama_num_ctx=4096, ollama_keep_alive="0s", ollama_reasoning_effort=None,
        intent_router_mode="deterministic", thread_history_enabled=False,
    )
    store = hearth_db_store(tmp_path)

    def say(text):
        return asyncio.run(chat(
            text, settings=settings, chat_id="local-chat", user_id="synthetic-user", prior_messages=[],
        ))

    def disk_write_failed(self, key, value):
        raise sqlite3.OperationalError("synthetic write failure")

    with monkeypatch.context() as failure:
        failure.setattr(HearthDbStore, "insert_preference", disk_write_failed)
        assert say("I’m vegetarian.") == "I couldn't save that to memory."
        assert store.list_preferences() == []

    assert "Saved to memory" in say("I’m vegetarian.")
    saved, = store.list_preferences()
    assert (saved.key, saved.value) == ("diet", "vegetarian")

    reply = say("I’m vegan.")
    assert "Saved to memory" not in reply
    assert "Want me to remember" not in reply
    assert store.list_preferences() == [saved]
