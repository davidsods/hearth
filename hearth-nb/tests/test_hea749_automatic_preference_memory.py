"""Synthetic local chat journey for HEA-749."""

import asyncio
import json

import httpx

from hearth_nb.app import HearthSettings, chat
from hearth_nb.document_memory import hearth_db_store


def test_local_chat_saves_reuses_and_can_undo_ordinary_preference(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "hearth.db"))
    for name in ("MEMORY_LEARN", "AUTOMATIC_MEMORY_SAVE", "UNDO"):
        monkeypatch.setenv(f"HEARTH_NB_{name}_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_THREAD_HISTORY_ENABLED", "0")
    classifier_key = "user.diet"

    async def ollama(_transport, request):
        assert request.url.host == "127.0.0.1"
        body = json.loads(request.content)
        messages = body["messages"]
        if request.url.path == "/api/chat":
            source = json.loads(messages[-1]["content"])["message"]
            # Simulate an overeager classifier. Hearth must screen sensitive input itself.
            value = "vegetarian" if "vegetarian" in source else "prefer"
            return httpx.Response(
                200, json={"message": {"content": json.dumps({"key": classifier_key, "value": value})}},
            )
        assert request.url.path == "/v1/chat/completions"
        if messages[-1]["content"] == "What should I make for dinner?":
            assert not any(m["role"] == "assistant" for m in messages)
            assert "diet: vegetarian" in messages[0]["content"]
            answer = "Try a vegetarian lentil curry."
        else:
            answer = "Thanks for telling me."
        choice = {"index": 0, "finish_reason": "stop"}
        if body.get("stream"):
            choice["delta"] = {"role": "assistant", "content": answer}
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                text=f"data: {json.dumps({'choices': [choice]})}\n\ndata: [DONE]\n\n",
            )
        choice["message"] = {"role": "assistant", "content": answer}
        return httpx.Response(200, json={"choices": [choice]})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", ollama)
    settings = HearthSettings(
        data_dir=tmp_path, ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="synthetic", ollama_api_key="synthetic", ollama_preload_on_startup=False,
        ollama_num_ctx=4096, ollama_keep_alive="0s", ollama_reasoning_effort=None,
        intent_router_mode="deterministic", thread_history_enabled=False,
    )
    store = hearth_db_store(tmp_path)

    def say(text, *, thread="first-chat"):
        return asyncio.run(chat(
            text, settings=settings, chat_id=thread, user_id="synthetic-user", prior_messages=[],
        ))

    disclosure = "I’m vegetarian."
    rejected = say(disclosure)
    assert "Saved to memory" not in rejected
    assert "Want me to remember" not in rejected
    assert store.list_preferences() == []

    classifier_key = "diet"
    reply = say(disclosure)
    assert "Saved to memory" in reply
    assert "Want me to remember" not in reply
    saved, = store.list_preferences()
    assert (saved.key, saved.value) == ("diet", "vegetarian")

    assert "Saved to memory" not in say(disclosure)
    assert store.list_preferences() == [saved]
    assert "vegetarian lentil curry" in say("What should I make for dinner?", thread="fresh-chat")
    assert "removed saved preference diet" in say("Undo that.")
    assert store.list_preferences() == []

    for secret in (
        "I prefer the password SyntheticPass.",
        "I prefer card number 4111 1111 1111 1111.",
        "I prefer account number FAKE123.",
        "I prefer ID number TEST789.",
    ):
        reply = say(secret)
        assert "Saved to memory" not in reply
        assert "Want me to remember" not in reply
        assert store.list_preferences() == []

    monkeypatch.delenv("HEARTH_NB_AUTOMATIC_MEMORY_SAVE_ENABLED")
    reply = say(disclosure)
    assert "Want me to remember" in reply
    assert "Saved to memory" not in reply
    assert store.list_preferences() == []
