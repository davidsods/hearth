"""HEA-196: eval nb adapter passes seeded thread history into chat()."""

from __future__ import annotations

from types import SimpleNamespace

from hearth_daemon.memory import MemoryStore
from hearth_nb.eval.agent_entry import _prior_messages_from_eval_memory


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