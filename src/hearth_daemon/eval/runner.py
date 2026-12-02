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
    last_tools: list[str] = []

    import hearth_daemon.session as session_mod

    original_chat = session_mod.chat

    async def tracking_chat(*args, **kwargs):
        deps = kwargs.get("deps")
        result = await original_chat(*args, **kwargs)
        if deps is not None:
            last_tools.clear()
            last_tools.extend(getattr(deps, "tools_invoked", []))
        return result

    session_mod.chat = tracking_chat  # type: ignore[assignment]

    def _emit(row: EvalCaseResult) -> None:
        if on_case_done is not None:
            on_case_done(row)

    try:
        if with_poisoned_history:
            for role, content in POISONED_THREAD_FIXTURE:
                memory.append_message(chat_id, role, content)  # type: ignore[arg-type]

        for case in cases:
            if not with_poisoned_history:
                memory.clear_thread(chat_id)
            last_tools.clear()
            start = time.perf_counter()
            try:
                turn = await asyncio.wait_for(
                    service.handle_turn(chat_id, case.prompt),
                    timeout=CASE_TIMEOUT_SEC,
                )
                reply = turn.reply
                reason_suffix = ""
            except asyncio.TimeoutError:
                reply = f"(eval case timed out after {CASE_TIMEOUT_SEC:.0f}s)"
                reason_suffix = "timeout"
            latency = time.perf_counter() - start
            tools = list(last_tools)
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
        session_mod.chat = original_chat  # type: ignore[assignment]
        memory.close()

    return results