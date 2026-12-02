"""Run eval cases through ConversationService + local Ollama."""

from __future__ import annotations

import tempfile
import time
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


@dataclass
class EvalCaseResult:
    case: EvalCase
    ok: bool
    reason: str
    reply: str
    latency_s: float


async def run_eval_suite(
    settings: Settings,
    *,
    cases: list[EvalCase] | None = None,
    with_poisoned_history: bool = False,
    temp_dir: Path | None = None,
) -> list[EvalCaseResult]:
    cases = cases or list(DEFAULT_EVAL_CASES)
    results: list[EvalCaseResult] = []

    work = temp_dir or Path(tempfile.mkdtemp(prefix="hearth-eval-"))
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

    chat_id = "eval-thread"

    try:
        if with_poisoned_history:
            for role, content in POISONED_THREAD_FIXTURE:
                memory.append_message(chat_id, role, content)  # type: ignore[arg-type]

        if not with_poisoned_history:
            for case in cases:
                memory.clear_thread(chat_id)
                start = time.perf_counter()
                turn = await service.handle_turn(chat_id, case.prompt)
                latency = time.perf_counter() - start
                ok, reason = check_expectation(
                    case,
                    turn.reply,
                    model_name=settings.ollama_model,
                    tool_names_used=[],
                )
                results.append(
                    EvalCaseResult(
                        case=case,
                        ok=ok,
                        reason=reason,
                        reply=turn.reply,
                        latency_s=latency,
                    )
                )
        else:
            for case in cases:
                start = time.perf_counter()
                turn = await service.handle_turn(chat_id, case.prompt)
                latency = time.perf_counter() - start
                ok, reason = check_expectation(
                    case,
                    turn.reply,
                    model_name=settings.ollama_model,
                    tool_names_used=[],
                )
                results.append(
                    EvalCaseResult(
                        case=case,
                        ok=ok,
                        reason=reason,
                        reply=turn.reply,
                        latency_s=latency,
                    )
                )
    finally:
        memory.close()

    return results