"""Memory eval expectations without Ollama (deterministic turns)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from hearth_daemon.agent import build_agent
from hearth_daemon.approvals import ApprovalGate, register_default_executors
from hearth_daemon.config import Settings
from hearth_daemon.eval.cases import MEMORY_EVAL_CASES, check_expectation
from hearth_daemon.memory import MemoryStore
from hearth_daemon.session import ConversationService
from hearth_daemon.skills.registry import SkillRegistry
from hearth_daemon.user_memory_store import forget_all_user_memories, save_user_memory


@pytest.mark.asyncio
@pytest.mark.parametrize("case", MEMORY_EVAL_CASES, ids=lambda c: c.name)
async def test_memory_eval_cases(case, tmp_path: Path) -> None:
    db = tmp_path / "eval.db"
    memory = MemoryStore(db)
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    skills = SkillRegistry(memory, tmp_path / "skills")
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=skills,
        agent=build_agent(Settings()),
        settings=Settings(),
    )
    forget_all_user_memories(memory)
    if case.name == "memory-what-remember":
        save_user_memory(
            memory,
            memory_key="sister",
            value="Maya",
            topic="family",
            user_turn_text="my sister is Maya",
        )
    turn = await service.handle_turn(f"eval:{case.name}", case.prompt)
    ok, reason = check_expectation(
        case,
        turn.reply,
        model_name="llama3.2",
        tool_names_used=turn.tools_invoked,
        memory=memory,
    )
    assert ok, reason