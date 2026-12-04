"""HEA-81: rel-recall-after-preturn must run the remember turn and grade durable recall."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic_ai.models.test import TestModel

from hearth_daemon.approvals import ApprovalGate, register_default_executors
from hearth_daemon.config import Settings
from hearth_daemon.eval.checks import BehaviorCheckConfig, check_behavior
from hearth_daemon.intent_router import TurnIntent, classify_turn_intent, resolve_turn_route
from hearth_daemon.eval.loader import REPO_ROOT, load_dataset
from hearth_daemon.eval.models import HearthEvalInputs
from hearth_daemon.eval.runner import EvalRunConfig, EvalRuntime, _run_case_inputs
from hearth_daemon.memory import MemoryStore
from hearth_daemon.session import ConversationService
from hearth_daemon.skills.registry import SkillRegistry
from hearth_daemon.turn_policy import preference_recall_key, route_turn

REMEMBER = "Remember that my favorite color is green"
RECALL = "What is my favorite color?"
CASE = "rel-recall-after-preturn"


def _recall_inputs_from_dataset() -> HearthEvalInputs:
    dataset = load_dataset(REPO_ROOT / "evals" / "reliability-memory.yaml")
    case = next(c for c in dataset.cases if c.name == CASE)
    return HearthEvalInputs.parse(case.inputs)


def _runtime(tmp_path: Path, reply: str) -> EvalRuntime:
    settings = Settings(data_dir=tmp_path / "cfg")
    config = EvalRunConfig(
        settings=settings,
        work_dir=tmp_path / "work",
        mode="full_agent",
        test_model=TestModel(call_tools=[], custom_output_text=reply, seed=42),
    )
    return EvalRuntime(config)


def _grade(reply: str, tools: list[str], memory: MemoryStore) -> tuple[bool, str]:
    return check_behavior(
        BehaviorCheckConfig(
            rule="preference_recall",
            preference_key="favorite_color",
            preference_value="green",
        ),
        reply,
        model_name="llama3.2",
        tool_names_used=tools,
        memory=memory,
    )


def _history_text(history: list[Any]) -> str:
    chunks: list[str] = []
    for msg in history:
        for part in getattr(msg, "parts", []) or []:
            content = getattr(part, "content", None)
            if isinstance(content, str):
                chunks.append(content)
    return "\n".join(chunks)


def test_parser_reads_preturns_key() -> None:
    parsed = HearthEvalInputs.parse(
        {"prompt": RECALL, "preturns": [REMEMBER], "restart_before_prompt": True}
    )
    assert parsed.pre_turns == [REMEMBER]
    assert parsed.restart_before_prompt is True
    # The old lookup key dropped the setup turn on every model.
    typo = HearthEvalInputs.parse({"prompt": RECALL, "peturns": [REMEMBER]})
    assert typo.pre_turns == []


def test_dataset_case_carries_preturn() -> None:
    parsed = _recall_inputs_from_dataset()
    assert parsed.prompt == RECALL
    assert parsed.pre_turns == [REMEMBER]
    assert parsed.restart_before_prompt is True


def test_recall_question_keeps_thread_history() -> None:
    assert preference_recall_key(RECALL) == "favorite_color"
    assert preference_recall_key("What's my favorite drink?") == "favorite_drink"
    assert preference_recall_key("What is the capital of France?") is None
    route = route_turn(RECALL)
    assert route.tool_profile == "none"
    assert route.omit_model_history is False
    factual = route_turn("What is the capital of France?")
    assert factual.omit_model_history is True


def test_recall_question_has_its_own_intent() -> None:
    assert classify_turn_intent(RECALL) == TurnIntent.PREFERENCE_RECALL
    assert classify_turn_intent("What is the capital of France?") == TurnIntent.QUESTION_NO_TOOLS
    assert classify_turn_intent("What is my downloads folder?") == TurnIntent.FILE_LOCAL


@pytest.mark.asyncio
async def test_hybrid_router_keeps_recall_off_the_ollama_classifier(monkeypatch) -> None:
    async def _must_not_run(*_a: Any, **_k: Any) -> TurnIntent | None:
        raise AssertionError("recall should route deterministically")

    monkeypatch.setattr(
        "hearth_daemon.intent_router_ollama.classify_turn_intent_ollama",
        _must_not_run,
    )
    route = await resolve_turn_route(RECALL, Settings(HEARTH_INTENT_ROUTER="hybrid"))
    assert route.turn_intent == TurnIntent.PREFERENCE_RECALL
    assert route.tool_profile == "none"
    assert route.omit_model_history is False


@pytest.mark.asyncio
async def test_rel_recall_passes_when_model_cannot_guess(tmp_path: Path) -> None:
    """A model that never says the fact still passes when memory recall works."""
    runtime = _runtime(tmp_path, "I don't have that stored.")
    parsed = _recall_inputs_from_dataset()
    try:
        out = await _run_case_inputs(runtime, parsed, CASE)
        ok, reason = _grade(out.reply, list(out.tools_invoked), runtime.memory)
        assert ok, reason
        assert "green" in out.reply.lower()
        assert "save_preference" not in out.tools_invoked
        fact = runtime.memory.get_preference("favorite_color")
        assert fact is not None and fact.value == "green"
        thread = [
            msg.content
            for msg in runtime.memory.get_recent_messages(f"eval:{CASE}", limit=20)
        ]
        assert REMEMBER in thread
        assert RECALL in thread
    finally:
        runtime.close()


@pytest.mark.asyncio
async def test_rel_recall_fails_when_durable_fact_is_wiped(tmp_path: Path) -> None:
    """A broken session (pre-turn saved, then the row is deleted) fails the case."""
    runtime = _runtime(tmp_path, "I don't have that stored.")
    try:
        chat_id = runtime.reset_case(CASE)
        await runtime.run_turn(chat_id, REMEMBER)
        assert runtime.memory.get_preference("favorite_color") is not None
        runtime.memory.delete_preference("favorite_color")
        runtime.service = runtime._build_service()
        out = await runtime.run_turn(chat_id, RECALL)
        ok, reason = _grade(out.reply, list(out.tools_invoked), runtime.memory)
        assert not ok
        assert "green" not in out.reply.lower()
        assert "should recall" in reason
    finally:
        runtime.close()


@pytest.mark.asyncio
async def test_rel_recall_fails_when_reply_guesses_without_the_row(tmp_path: Path) -> None:
    """Guessing the value does not pass once durable memory has lost the fact."""
    runtime = _runtime(tmp_path, "Your favorite color is green.")
    try:
        chat_id = runtime.reset_case(CASE)
        await runtime.run_turn(chat_id, REMEMBER)
        runtime.memory.delete_preference("favorite_color")
        runtime.service = runtime._build_service()
        out = await runtime.run_turn(chat_id, RECALL)
        ok, reason = _grade(out.reply, list(out.tools_invoked), runtime.memory)
        assert not ok
        assert "missing from DB" in reason
    finally:
        runtime.close()


@pytest.mark.asyncio
async def test_wiped_fact_still_replays_preturn_into_model_history(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=SkillRegistry(memory, tmp_path / "skills"),
        agent=MagicMock(),
        settings=Settings(),
    )
    captured: list[list[Any]] = []

    import hearth_daemon.session as session_mod

    async def capture_chat(*_a: Any, **kwargs: Any) -> str:
        captured.append(list(kwargs.get("message_history") or []))
        return "I don't have that stored."

    original = session_mod.chat
    session_mod.chat = AsyncMock(side_effect=capture_chat)  # type: ignore[assignment]
    try:
        saved = await service.handle_turn("chat-1", REMEMBER)
        assert saved.preference_saved == ("favorite_color", "green")
        memory.delete_preference("favorite_color")
        recalled = await service.handle_turn("chat-1", RECALL)
        assert "green" not in recalled.reply.lower()
        assert captured
        assert REMEMBER in _history_text(captured[-1])
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()
