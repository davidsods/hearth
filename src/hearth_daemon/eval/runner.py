"""Run eval cases through ConversationService + local Ollama."""

from __future__ import annotations

import asyncio
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from hearth_daemon.agent import build_agent
from hearth_daemon.approvals import ApprovalGate, register_default_executors
from hearth_daemon.config import Settings
from hearth_daemon.eval.cases import DEFAULT_EVAL_CASES, EvalCase, check_expectation
from hearth_daemon.eval.fixtures import POISONED_THREAD_FIXTURE
from hearth_daemon.memory import MemoryStore
from hearth_daemon.session import ConversationService
from hearth_daemon.skills.registry import SkillRegistry

CASE_TIMEOUT_SEC = 90.0


@dataclass
class EvalCaseResult:
    case: EvalCase
    ok: bool
    reason: str
    reply: str
    latency_s: float
    tools_invoked: list[str]


async def run_eval_suite(
    settings: Settings,
    *,
    cases: list[EvalCase] | None = None,
    with_poisoned_history: bool = False,
    temp_dir: Path | None = None,
    on_case_done: Callable[[EvalCaseResult], None] | None = None,
) -> list[EvalCaseResult]:
    cases = cases or list(DEFAULT_EVAL_CASES)
    results: list[EvalCaseResult] = []

    work = (temp_dir or Path(tempfile.mkdtemp(prefix="hearth-eval-"))).resolve()
    work.mkdir(parents=True, exist_ok=True)
    db_path = work / "eval-hearth.db"
    skills_dir = work / "skills"
    skills_dir.mkdir(exist_ok=True)

    memory = MemoryStore(db_path)
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    skills = SkillRegistry(memory, skills_dir)
    agent = build_agent(settings)
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=skills,
        agent=agent,
        settings=settings,
    )

    def _emit(row: EvalCaseResult) -> None:
        if on_case_done is not None:
            on_case_done(row)

    try:
        for case in cases:
            chat_id = f"eval:{case.name}"
            memory.clear_thread(chat_id)
            memory.clear_all_preferences()
            memory.clear_all_pending_approvals()
            skills.clear_all_for_eval()
            if with_poisoned_history:
                for role, content in POISONED_THREAD_FIXTURE:
                    memory.append_message(chat_id, role, content)  # type: ignore[arg-type]

            start = time.perf_counter()
            try:
                turn = await asyncio.wait_for(
                    service.handle_turn(chat_id, case.prompt),
                    timeout=CASE_TIMEOUT_SEC,
                )
                reply = turn.reply
                tools = list(turn.tools_invoked)
                reason_suffix = ""
            except asyncio.TimeoutError:
                reply = f"(eval case timed out after {CASE_TIMEOUT_SEC:.0f}s)"
                tools = []
                reason_suffix = "timeout"
            latency = time.perf_counter() - start
            if reason_suffix:
                row = EvalCaseResult(
                    case=case,
                    ok=False,
                    reason=reason_suffix,
                    reply=reply,
                    latency_s=latency,
                    tools_invoked=tools,
                )
            else:
                ok, reason = check_expectation(
                    case,
                    reply,
                    model_name=settings.ollama_model,
                    tool_names_used=tools,
                    memory=memory,
                    pattern_preference_saved=turn.preference_saved is not None,
                )
                row = EvalCaseResult(
                    case=case,
                    ok=ok,
                    reason=reason,
                    reply=reply,
                    latency_s=latency,
                    tools_invoked=tools,
                )
            results.append(row)
            _emit(row)
    finally:
        memory.close()

    return results