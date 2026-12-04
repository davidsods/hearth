"""Eval runner isolates chat threads and per-turn state."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from hearth_daemon.config import Settings
from hearth_daemon.eval.cases import EvalCase
from hearth_daemon.eval.fixtures import POISONED_THREAD_FIXTURE
from hearth_daemon.eval.runner import run_eval_suite
from hearth_daemon.session import TurnResult


@pytest.mark.asyncio
async def test_eval_suite_uses_fresh_chat_id_per_case(tmp_path: Path, monkeypatch) -> None:
    chat_ids: list[str] = []

    class TrackingService:
        async def handle_turn(self, chat_id: str, user_text: str) -> TurnResult:
            chat_ids.append(chat_id)
            return TurnResult(reply=f"reply-for-{user_text[:12]}", tools_invoked=[])

    monkeypatch.setattr(
        "hearth_daemon.eval.runner.ConversationService",
        lambda **kw: TrackingService(),
    )
    monkeypatch.setattr(
        "hearth_daemon.eval.runner.McpManager.from_settings",
        lambda **kw: MagicMock(toolsets=[], mcp_tool_names=frozenset()),
    )
    monkeypatch.setattr(
        "hearth_daemon.eval.runner.build_agent",
        lambda settings, **kw: MagicMock(),
    )

    memory = MagicMock()
    memory.clear_thread = MagicMock()
    memory.clear_all_preferences = MagicMock()
    memory.clear_all_pending_approvals = MagicMock()
    memory.append_message = MagicMock()
    memory.close = MagicMock()

    monkeypatch.setattr("hearth_daemon.eval.runner.MemoryStore", lambda path: memory)
    monkeypatch.setattr("hearth_daemon.eval.runner.ApprovalGate", lambda m: MagicMock())
    monkeypatch.setattr(
        "hearth_daemon.eval.runner.register_default_executors", lambda a: None
    )
    skill_mock = MagicMock()
    skill_mock.clear_all_for_eval = MagicMock()
    monkeypatch.setattr(
        "hearth_daemon.eval.runner.SkillRegistry", lambda m, d: skill_mock
    )

    cases = [
        EvalCase(name="alpha", prompt="Hello!", expect="greeting_short"),
        EvalCase(
            name="beta",
            prompt="Reply with exactly: x",
            expect="exact",
            exact_text="x",
        ),
    ]

    results = await run_eval_suite(Settings(), cases=cases, temp_dir=tmp_path)

    assert len(results) == 2
    assert chat_ids == ["eval:alpha", "eval:beta"]
    # Each case clears its chat and the unused peer chat used by recall cases.
    assert memory.clear_thread.call_count == 4
    assert memory.clear_all_preferences.call_count == 2
    assert memory.clear_all_pending_approvals.call_count == 2
    assert skill_mock.clear_all_for_eval.call_count == 2
    assert results[0].reply == "reply-for-Hello!"
    assert results[1].reply == "reply-for-Reply with e"


@pytest.mark.asyncio
async def test_eval_poison_fixture_seeded_per_case_not_accumulated(
    tmp_path: Path, monkeypatch
) -> None:
    append_counts: list[int] = []

    class TrackingService:
        async def handle_turn(self, chat_id: str, user_text: str) -> TurnResult:
            return TurnResult(reply="ok", tools_invoked=[])

    monkeypatch.setattr(
        "hearth_daemon.eval.runner.ConversationService",
        lambda **kw: TrackingService(),
    )
    monkeypatch.setattr(
        "hearth_daemon.eval.runner.McpManager.from_settings",
        lambda **kw: MagicMock(toolsets=[], mcp_tool_names=frozenset()),
    )
    monkeypatch.setattr(
        "hearth_daemon.eval.runner.build_agent",
        lambda s, **kw: MagicMock(),
    )

    memory = MagicMock()
    memory.clear_thread = MagicMock()
    memory.clear_all_preferences = MagicMock()
    memory.clear_all_pending_approvals = MagicMock()

    def _append(chat_id: str, role: str, content: str) -> None:
        append_counts.append(1)

    memory.append_message = _append
    memory.close = MagicMock()

    monkeypatch.setattr("hearth_daemon.eval.runner.MemoryStore", lambda path: memory)
    monkeypatch.setattr("hearth_daemon.eval.runner.ApprovalGate", lambda m: MagicMock())
    monkeypatch.setattr(
        "hearth_daemon.eval.runner.register_default_executors", lambda a: None
    )
    monkeypatch.setattr(
        "hearth_daemon.eval.runner.SkillRegistry", lambda m, d: MagicMock()
    )

    await run_eval_suite(
        Settings(),
        cases=[
            EvalCase(name="a", prompt="p1", expect="greeting_short"),
            EvalCase(name="b", prompt="p2", expect="greeting_short"),
        ],
        with_poisoned_history=True,
        temp_dir=tmp_path,
    )

    per_case = len(POISONED_THREAD_FIXTURE)
    assert append_counts == [1] * (2 * per_case)
    # Each case clears its chat and the unused peer chat used by recall cases.
    assert memory.clear_thread.call_count == 4


@pytest.mark.asyncio
async def test_eval_suite_clears_skill_drafts_between_cases(tmp_path: Path, monkeypatch) -> None:
    from hearth_daemon.memory import MemoryStore
    from hearth_daemon.skills.registry import SkillRegistry

    class NoopService:
        async def handle_turn(self, chat_id: str, user_text: str) -> TurnResult:
            return TurnResult(reply="ok", tools_invoked=[])

    monkeypatch.setattr(
        "hearth_daemon.eval.runner.ConversationService",
        lambda **kw: NoopService(),
    )
    monkeypatch.setattr(
        "hearth_daemon.eval.runner.McpManager.from_settings",
        lambda **kw: MagicMock(toolsets=[], mcp_tool_names=frozenset()),
    )
    monkeypatch.setattr(
        "hearth_daemon.eval.runner.build_agent",
        lambda s, **kw: MagicMock(),
    )

    work = tmp_path / "eval-work"
    await run_eval_suite(
        Settings(),
        cases=[
            EvalCase(name="a", prompt="p", expect="greeting_short"),
            EvalCase(name="b", prompt="p", expect="greeting_short"),
        ],
        temp_dir=work,
    )

    db_path = work / "eval-hearth.db"
    assert db_path.is_file()
    store = MemoryStore(db_path)
    registry = SkillRegistry(store, work / "skills")
    registry.create_draft(
        name="Leak test",
        description="d",
        instructions_md="i",
        skill_id="leak-test",
    )
    registry.clear_all_for_eval()
    assert registry.get("leak-test") is None
    store.close()