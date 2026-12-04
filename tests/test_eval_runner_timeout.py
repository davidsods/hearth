"""Eval runner per-case timeout."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from hearth_daemon.config import Settings
from hearth_daemon.eval.cases import EvalCase
from hearth_daemon.eval.runner import (
    CASE_TIMEOUT_SEC,
    compute_run_timeout_sec,
    run_eval_suite,
)


@pytest.mark.asyncio
async def test_eval_case_timeout_fails_fast(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("hearth_daemon.eval.runner.CASE_TIMEOUT_SEC", 0.05)

    class SlowService:
        async def handle_turn(self, chat_id: str, user_text: str):
            await asyncio.sleep(10)
            from hearth_daemon.session import TurnResult

            return TurnResult(reply="never")

    monkeypatch.setattr(
        "hearth_daemon.eval.runner.ConversationService",
        lambda **kw: SlowService(),
    )
    monkeypatch.setattr(
        "hearth_daemon.eval.runner.McpManager.from_settings",
        lambda **kw: MagicMock(toolsets=[], mcp_tool_names=frozenset()),
    )
    monkeypatch.setattr(
        "hearth_daemon.eval.runner.build_agent",
        lambda settings, **kw: MagicMock(),
    )
    monkeypatch.setattr(
        "hearth_daemon.eval.runner.MemoryStore",
        lambda path: MagicMock(
            append_message=MagicMock(),
            clear_thread=MagicMock(),
            clear_all_preferences=MagicMock(),
            clear_all_pending_approvals=MagicMock(),
            close=MagicMock(),
        ),
    )
    monkeypatch.setattr(
        "hearth_daemon.eval.runner.ApprovalGate",
        lambda m: MagicMock(),
    )
    monkeypatch.setattr(
        "hearth_daemon.eval.runner.register_default_executors",
        lambda a: None,
    )
    monkeypatch.setattr(
        "hearth_daemon.eval.runner.SkillRegistry",
        lambda m, d: MagicMock(),
    )

    emitted = []

    results = await run_eval_suite(
        Settings(),
        cases=[EvalCase(name="slow", prompt="wait", expect="greeting_short")],
        temp_dir=tmp_path,
        on_case_done=lambda r: emitted.append(r),
    )
    assert len(results) == 1
    assert not results[0].ok
    assert results[0].reason == "timeout"
    assert len(emitted) == 1


def test_run_timeout_scales_with_cases_and_repeat() -> None:
    assert compute_run_timeout_sec(11, 1) > 11 * CASE_TIMEOUT_SEC
    assert compute_run_timeout_sec(11, 3) > compute_run_timeout_sec(11, 1)