"""HEA-196: eval nb adapter passes seeded thread history into chat()."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from hearth_daemon.memory import MemoryStore
from hearth_nb.eval.agent_entry import _prior_messages_from_eval_memory, run_nb_full_agent_turn
from test_nb_thread_history import FLAG, _messages, model  # noqa: F401 (fixture)


def test_prior_messages_from_eval_memory_excludes_current_turn(tmp_path) -> None:
    """Harness seeding in the throwaway eval DB is visible to nb as prior turns."""
    db = tmp_path / "eval.db"
    memory = MemoryStore(db)
    chat_id = "eval:hea196"
    memory.append_message(chat_id, "user", "Earlier question")
    memory.append_message(chat_id, "assistant", "Earlier answer")
    memory.append_message(chat_id, "user", "Current prompt")

    runtime = SimpleNamespace(memory=memory)
    prior = _prior_messages_from_eval_memory(runtime, chat_id)
    assert prior == [("user", "Earlier question"), ("assistant", "Earlier answer")]


def test_eval_preturns_share_chat_id_and_use_throwaway_store(model, monkeypatch, tmp_path):
    requests, replies = model
    monkeypatch.setenv(FLAG, "1")
    replies.extend(["Would you like the compact layout?", "Understood."])
    work = tmp_path / "eval"
    work.mkdir()
    db_path = work / "eval-hearth.db"
    memory = MemoryStore(db_path)
    runtime = SimpleNamespace(
        config=SimpleNamespace(settings=SimpleNamespace(
            ollama_base_url="http://127.0.0.1:11434/v1", ollama_model="llama3.2", ollama_num_ctx=4096,
        )),
        db_path=db_path,
        memory=memory,
    )

    async def preturn_and_prompt():
        await run_nb_full_agent_turn(runtime, "eval:layout", "Help me choose a layout", case_timeout_sec=5)
        await run_nb_full_agent_turn(runtime, "eval:layout", "Yes", case_timeout_sec=5)

    try:
        asyncio.run(preturn_and_prompt())
    finally:
        memory.close()
    assert requests[-1]["messages"][1:] == _messages(
        ("user", "Help me choose a layout"),
        ("assistant", "Would you like the compact layout?"),
        ("user", "Yes"),
    )[1:]
    assert list((work / "nb-agent" / "nb").rglob("sessions.sqlite3"))
    assert not list((tmp_path / "data").rglob("sessions.sqlite3"))