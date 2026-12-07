"""Run eval datasets through ConversationService (+ optional TestModel)."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import os
import tempfile
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

from hearth_daemon.agent import AgentDeps, chat
from hearth_daemon.eval.metrics import RunMetrics, peak_rss_mb, _percentile
from hearth_daemon.eval.reliability import (
    DEFAULT_PER_CASE_MIN_PASS_RATE,
    min_passes_for_repeat,
    outcome_consistent,
    tool_sequence_variance,
    tools_from_run,
)

from pydantic_evals import Dataset, set_eval_attribute
from pydantic_evals.lifecycle import CaseLifecycle
from pydantic_evals.reporting import EvaluationReport, ReportCase
from pydantic_ai.models.test import TestModel

from hearth_daemon.agent import build_agent
from hearth_daemon.approvals import ApprovalGate, register_default_executors
from hearth_daemon.config import Settings
from hearth_daemon.eval.document_fixtures import materialize_eval_document, safe_case_dir
from hearth_daemon.eval.fixtures import POISONED_THREAD_FIXTURE
from hearth_daemon.eval.models import HearthEvalInputs, HearthEvalOutput, output_to_dict
from hearth_daemon.memory import MemoryStore
from hearth_daemon.session import ConversationService
from hearth_daemon.skills.registry import SkillRegistry

CASE_TIMEOUT_SEC = 90.0
DEFAULT_RUN_TIMEOUT_SEC = 3600.0


def compute_run_timeout_sec(
    num_cases: int, repeat: int, case_timeout_sec: float = CASE_TIMEOUT_SEC
) -> float:
    """Wall-clock cap for an entire dataset run (cases × repeat + margin)."""
    budget = num_cases * repeat * case_timeout_sec + 120.0
    return min(DEFAULT_RUN_TIMEOUT_SEC, max(120.0, budget))


EvalMode = Literal["full_agent", "model_only"]
EvalEngine = Literal["old", "nb"]
_current_case: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "hearth_eval_case", default=None
)
_current_mock_call_tools: contextvars.ContextVar[tuple[str, ...] | None] = (
    contextvars.ContextVar("hearth_eval_mock_call_tools", default=None)
)
_current_mock_reply: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "hearth_eval_mock_reply", default=None
)


@dataclass
class EvalRunConfig:
    settings: Settings
    work_dir: Path
    with_poisoned_history: bool = False
    test_model: TestModel | None = None
    web_fixture: dict[str, str] | None = None
    mode: EvalMode = "full_agent"
    eval_seed: int = 42
    case_timeout_sec: float = CASE_TIMEOUT_SEC
    run_timeout_sec: float = DEFAULT_RUN_TIMEOUT_SEC
    engine: EvalEngine = "old"


def _apply_nb_stub_capability_flags(meta: dict[str, Any], case_name: str) -> dict[str, str | None]:
    """Force flag-off env for stub refusal eval rows while nb reminders default on."""
    capability = str(meta.get("capability") or "")
    if capability != "reminder" or "stub" not in case_name.lower():
        return {}
    flag = "HEARTH_NB_REMINDERS_ENABLED"
    backup = {flag: os.environ.get(flag)}
    os.environ[flag] = "0"
    return backup


class HearthEvalLifecycle(CaseLifecycle):
    _nb_stub_flag_backup: dict[str, str | None] | None = None

    async def setup(self) -> None:
        _current_case.set(self.case.name)
        meta = self.case.metadata if isinstance(self.case.metadata, dict) else {}
        raw_tools = meta.get("mock_call_tools")
        if raw_tools is None:
            _current_mock_call_tools.set(None)
        else:
            _current_mock_call_tools.set(tuple(str(t) for t in raw_tools))
        raw_reply = meta.get("mock_reply")
        _current_mock_reply.set(str(raw_reply) if raw_reply is not None else None)
        self._nb_stub_flag_backup = _apply_nb_stub_capability_flags(meta, self.case.name or "")

    async def teardown(self, result: object = None) -> None:
        del result
        backup = self._nb_stub_flag_backup
        if backup:
            for key, previous in backup.items():
                if previous is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = previous
        self._nb_stub_flag_backup = None


def _effective_test_model(base: TestModel | None) -> TestModel | None:
    """Per-case TestModel overrides (metadata) for hermetic CI runs."""
    if base is None:
        return None
    override_tools = _current_mock_call_tools.get()
    override_reply = _current_mock_reply.get()
    if override_tools is None and override_reply is None:
        return base
    call_tools = list(override_tools) if override_tools is not None else list(base.call_tools)
    reply = override_reply if override_reply is not None else base.custom_output_text
    return TestModel(
        call_tools=call_tools,
        custom_output_text=reply,
        seed=base.seed,
    )


class EvalRuntime:
    """Per-dataset conversation runtime (shared DB, isolated per case chat id)."""

    def __init__(self, config: EvalRunConfig) -> None:
        self.config = config
        work = config.work_dir.resolve()
        work.mkdir(parents=True, exist_ok=True)
        self.db_path = work / "eval-hearth.db"
        self.skills_dir = work / "skills"
        self.skills_dir.mkdir(exist_ok=True)
        self.memory = MemoryStore(self.db_path)
        self.approvals = ApprovalGate(self.memory)
        register_default_executors(self.approvals)
        self.skills = SkillRegistry(self.memory, self.skills_dir)
        self.agent = build_agent(config.settings)
        self._fetch_page_text_original: Any = None
        self._search_web_urls_original: Any = None
        self._fetch_fail_hosts: dict[str, int] = {}
        if config.web_fixture:
            self._install_web_fixture(config.web_fixture)
        self.service = self._build_service()

    def _build_service(self) -> ConversationService:
        return ConversationService(
            memory=self.memory,
            approvals=self.approvals,
            skills=self.skills,
            agent=self.agent,
            settings=self.config.settings,
        )

    def _install_web_fixture(
        self,
        fixtures: dict[str, str],
        *,
        fail_hosts: dict[str, int] | None = None,
    ) -> None:
        import httpx

        import hearth_daemon.tools.web_research as web_research

        if self._fetch_page_text_original is None:
            self._fetch_page_text_original = web_research.fetch_page_text
        original = self._fetch_page_text_original
        if fail_hosts:
            self._fetch_fail_hosts = dict(fail_hosts)

        async def _stub(
            url: str,
            max_bytes: int = 0,
            client: Any | None = None,
            timeout: float = 15.0,
        ) -> str:
            for host, status in self._fetch_fail_hosts.items():
                if host in url:
                    req = httpx.Request("GET", url)
                    resp = httpx.Response(status, request=req)
                    raise httpx.HTTPStatusError(
                        f"fixture HTTP {status}",
                        request=req,
                        response=resp,
                    )
            for key, html in fixtures.items():
                if key in url:
                    cap = max_bytes if max_bytes > 0 else len(html)
                    return html[:cap]
            return await original(
                url, max_bytes=max_bytes, client=client, timeout=timeout
            )

        web_research.fetch_page_text = _stub  # type: ignore[assignment]

    def _install_hermetic_search(self, urls: list[str]) -> None:
        from hearth_daemon.research_url_policy import normalize_research_url

        import hearth_daemon.tools.web_search as web_search

        if self._search_web_urls_original is None:
            self._search_web_urls_original = web_search.search_web_urls
        normalized = [normalize_research_url(u) for u in urls]

        async def _stub(
            query: str,
            *,
            max_results: int = 5,
            client: Any | None = None,
        ) -> list[str]:
            _ = query
            _ = client
            return normalized[:max_results]

        web_search.search_web_urls = _stub  # type: ignore[assignment]

    def _restore_web_patches(self) -> None:
        self._fetch_fail_hosts = {}
        if self._fetch_page_text_original is not None:
            import hearth_daemon.tools.web_research as web_research

            web_research.fetch_page_text = self._fetch_page_text_original  # type: ignore[assignment]
        if self._search_web_urls_original is not None:
            import hearth_daemon.tools.web_search as web_search

            web_search.search_web_urls = self._search_web_urls_original  # type: ignore[assignment]

    def close(self) -> None:
        self._restore_web_patches()
        self.memory.close()

    def reset_case(
        self, case_name: str, *, with_poisoned_history: bool = False
    ) -> str:
        chat_id = f"eval:{case_name}"
        self.memory.clear_thread(chat_id)
        self.memory.clear_thread(f"{chat_id}:other")
        from hearth_daemon.notebook_store import clear_notebook_for_eval

        clear_notebook_for_eval(self.memory)
        self.memory.clear_all_preferences()
        self.memory.clear_all_pending_approvals()
        self.skills.clear_all_for_eval()
        poison = with_poisoned_history or self.config.with_poisoned_history
        if poison:
            for role, content in POISONED_THREAD_FIXTURE:
                self.memory.append_message(chat_id, role, content)  # type: ignore[arg-type]
        return chat_id

    def seed_poison_peer(self, case_name: str) -> None:
        peer_id = f"eval:{case_name}:peer"
        self.memory.clear_thread(peer_id)
        for role, content in POISONED_THREAD_FIXTURE:
            self.memory.append_message(peer_id, role, content)  # type: ignore[arg-type]

    async def run_model_only_turn(self, chat_id: str, prompt: str) -> HearthEvalOutput:
        prior = self.memory.get_recent_messages(chat_id, limit=40)
        from hearth_daemon.thread_history import build_model_message_history

        history = build_model_message_history(
            prior, tool_profile="none", limit=40, current_user_text=prompt
        )
        tools_invoked: list[str] = []
        deps = AgentDeps(
            memory=self.memory,
            approvals=self.approvals,
            skills=self.skills,
            chat_id=str(chat_id),
            user_turn_text=prompt,
            tool_profile="none",
            ollama_model=self.config.settings.ollama_model,
            tools_invoked=tools_invoked,
        )
        self.memory.append_message(chat_id, "user", prompt)
        model = _effective_test_model(self.config.test_model)
        with self.service.turn_trace(
            chat_id=chat_id, user_text=prompt, source="eval", label=_current_case.get() or ""
        ) as tt:
            tt.intent = "model_only"
            out = await self._model_only_inner(chat_id, prompt, history, deps, model, tools_invoked)
            tt.final_reply = out.reply
            tt.tools_invoked = list(out.tools_invoked)
            if out.timed_out:
                tt.status = "timeout"
            out.trace_id = tt.trace_id
        return out

    async def _model_only_inner(
        self, chat_id: str, prompt: str, history: Any, deps: Any, model: Any, tools_invoked: list[str]
    ) -> HearthEvalOutput:
        try:
            reply = await asyncio.wait_for(
                chat(
                    self.agent,
                    deps=deps,
                    user_text=prompt,
                    message_history=history,
                    disable_tools=True,
                    model=model,
                    settings=self.config.settings,
                ),
                timeout=self.config.case_timeout_sec,
            )
        except asyncio.TimeoutError:
            return HearthEvalOutput(
                reply=f"(eval case timed out after {self.config.case_timeout_sec:.0f}s)",
                timed_out=True,
            )
        self.memory.append_message(chat_id, "assistant", reply or "")
        return HearthEvalOutput(reply=reply or "", tools_invoked=list(tools_invoked))

    async def run_turn(
        self,
        chat_id: str,
        prompt: str,
        *,
        inbound_document: Any | None = None,
    ) -> HearthEvalOutput:
        if self.config.mode == "model_only" and inbound_document is None:
            return await self.run_model_only_turn(chat_id, prompt)
        model = _effective_test_model(self.config.test_model)
        label = _current_case.get() or ""
        # HEA-77: open the trace here so the id survives timeouts; handle_turn joins it.
        opener = getattr(self.service, "turn_trace", None)
        trace_cm = (
            opener(chat_id=chat_id, user_text=prompt, source="eval", label=label)
            if callable(opener)
            else contextlib.nullcontext(None)
        )
        with trace_cm as tt:
            if self.config.engine == "nb":
                if model is not None or inbound_document is not None:
                    from hearth_daemon.eval.nb_engine_support import unsupported_eval_output

                    return unsupported_eval_output(
                        "nb engine refused old-runtime turn (mock or inbound document)"
                    )
                from hearth_nb.eval.agent_entry import run_nb_full_agent_turn

                try:
                    return await run_nb_full_agent_turn(
                        self,
                        chat_id,
                        prompt,
                        case_timeout_sec=self.config.case_timeout_sec,
                        trace_ctx=tt,
                    )
                except asyncio.TimeoutError:
                    if tt is not None:
                        tt.status = "timeout"
                    return HearthEvalOutput(
                        reply=(
                            f"(eval case timed out after {self.config.case_timeout_sec:.0f}s)"
                        ),
                        timed_out=True,
                        trace_id=getattr(tt, "trace_id", "") or "",
                    )
            kwargs: dict[str, Any] = {}
            if model is not None:
                kwargs["model_override"] = model
            if inbound_document is not None:
                kwargs["inbound_document"] = inbound_document
            turn_task = asyncio.create_task(
                self.service.handle_turn(chat_id, prompt, **kwargs)
            )
            try:
                turn = await asyncio.wait_for(
                    turn_task, timeout=self.config.case_timeout_sec
                )
            except asyncio.TimeoutError:
                turn_task.cancel()
                try:
                    await turn_task
                except asyncio.CancelledError:
                    pass
                if tt is not None:
                    tt.status = "timeout"
                return HearthEvalOutput(
                    reply=(
                        f"(eval case timed out after {self.config.case_timeout_sec:.0f}s)"
                    ),
                    timed_out=True,
                    trace_id=getattr(tt, "trace_id", "") or "",
                )
            pref = None
            if turn.preference_saved:
                pref = turn.preference_saved
            return HearthEvalOutput(
                reply=turn.reply,
                tools_invoked=list(turn.tools_invoked),
                pattern_preference_saved=pref is not None,
                preference_key=pref[0] if pref else None,
                preference_value=pref[1] if pref else None,
                pending_approval=self.approvals.has_pending(chat_id),
                trace_id=(getattr(tt, "trace_id", "") or getattr(turn, "trace_id", "") or ""),
            )


def _parse_inputs(raw: Any) -> HearthEvalInputs:
    return HearthEvalInputs.parse(raw)


async def _run_case_inputs(runtime: EvalRuntime, parsed: HearthEvalInputs, case_name: str) -> HearthEvalOutput:
    runtime._restore_web_patches()
    chat_id = runtime.reset_case(
        case_name, with_poisoned_history=parsed.with_poisoned_history
    )
    if parsed.poison_peer_chat:
        runtime.seed_poison_peer(case_name)
    fixtures: dict[str, str] = dict(runtime.config.web_fixture or {})
    if parsed.web_fixture_url and parsed.web_fixture_html:
        fixtures[parsed.web_fixture_url] = parsed.web_fixture_html
    fail_hosts = dict(parsed.web_fetch_fail_hosts)
    if fixtures or fail_hosts:
        runtime._install_web_fixture(fixtures, fail_hosts=fail_hosts)
    if parsed.hermetic_search_urls:
        runtime._install_hermetic_search(parsed.hermetic_search_urls)

    for pre in parsed.pre_turns:
        await runtime.run_turn(chat_id, pre)

    if parsed.seed_messages:
        chat_id = runtime.reset_case(
            case_name, with_poisoned_history=parsed.with_poisoned_history
        )
        if parsed.poison_peer_chat:
            runtime.seed_poison_peer(case_name)
        for msg in parsed.seed_messages:
            runtime.memory.append_message(
                chat_id,
                msg.get("role", "user"),
                msg.get("content", ""),
            )
        if fixtures or fail_hosts:
            runtime._install_web_fixture(fixtures, fail_hosts=fail_hosts)
        if parsed.hermetic_search_urls:
            runtime._install_hermetic_search(parsed.hermetic_search_urls)
    if parsed.history_pad_chars > 0:
        _seed_history_padding(runtime, chat_id, parsed.history_pad_chars)

    if parsed.peer_seed_messages:
        peer_id = f"{chat_id}:other"
        runtime.memory.clear_thread(peer_id)
        for msg in parsed.peer_seed_messages:
            runtime.memory.append_message(
                peer_id,
                msg.get("role", "user"),  # type: ignore[arg-type]
                msg.get("content", ""),
            )

    if parsed.restart_before_prompt:
        runtime.service = runtime._build_service()
    if (
        parsed.history_pad_chars > 0
        or parsed.force_summary_failure
        or parsed.summary_model_text is not None
    ):
        runtime.service.settings = runtime.service.settings.model_copy(
            update={"thread_summary_enabled": True}
        )
    runtime.service.force_summary_failure = parsed.force_summary_failure
    if parsed.summary_model_text is not None:
        canned = parsed.summary_model_text

        async def _canned_summary(_notes: str) -> str:
            return canned

        runtime.service.summary_model_caller = _canned_summary
    else:
        runtime.service.summary_model_caller = None

    from hearth_daemon.notebook_store import set_note_write_failure_for_eval as _daemon_note_fail

    _daemon_note_fail(parsed.simulate_note_write_failure)
    if runtime.config.engine == "nb":
        from hearth_nb.notebook.store import set_note_write_failure_for_eval as _nb_note_fail

        _nb_note_fail(parsed.simulate_note_write_failure)
    try:
        doc_root = runtime.config.work_dir / "doc-fixtures" / safe_case_dir(case_name)
        if parsed.pre_document:
            pre_doc = materialize_eval_document(parsed.pre_document, doc_root / "pre")
            caption = str(
                parsed.pre_document.get("caption") or "Please summarize this document."
            )
            await runtime.run_turn(chat_id, caption, inbound_document=pre_doc)
        if parsed.document:
            inbound = materialize_eval_document(parsed.document, doc_root / "turn")
            out = await runtime.run_turn(chat_id, parsed.prompt, inbound_document=inbound)
        else:
            out = await runtime.run_turn(chat_id, parsed.prompt)
    finally:
        _daemon_note_fail(False)
        if runtime.config.engine == "nb":
            from hearth_nb.notebook.store import set_note_write_failure_for_eval as _nb_note_fail

            _nb_note_fail(False)
    set_eval_attribute("model_name", runtime.config.settings.ollama_model)
    set_eval_attribute("tools_invoked", out.tools_invoked)
    set_eval_attribute("memory", runtime.memory)
    pending = (
        out.pending_approval
        if runtime.config.engine == "nb"
        else runtime.approvals.has_pending(chat_id)
    )
    set_eval_attribute("pending_approval", pending)
    set_eval_attribute("chat_id", chat_id)
    set_eval_attribute("thread_summary", runtime.memory.get_thread_summary(chat_id))
    return out


def _seed_history_padding(runtime: EvalRuntime, chat_id: str, chars: int) -> None:
    """Append user turns of the word "padding" so older facts fall outside the window.

    The filler has no " is ", so the extractive summary cannot treat it as a fact.
    """
    chunk = "padding " * 40
    remaining = chars
    while remaining > 0:
        piece = chunk[:remaining]
        runtime.memory.append_message(chat_id, "user", piece)
        remaining -= len(piece)


def expected_skip_from_metadata(metadata: Any) -> tuple[bool, str]:
    if not isinstance(metadata, dict):
        return False, ""
    hermetic = os.environ.get("HEARTH_EVAL_HERMETIC_ONLY", "").lower() in (
        "1",
        "true",
        "yes",
    )
    if hermetic and metadata.get("requires_live_web"):
        return True, "requires_live_web skipped (hermetic eval)"
    if hermetic and metadata.get("requires_ollama_intent_router"):
        return True, "requires_ollama_intent_router skipped (hermetic eval)"
    if hermetic and metadata.get("ci_skip_hermetic"):
        reason = str(
            metadata.get("expected_skip_reason") or "ci_skip_hermetic (Mac/Ollama only)"
        )
        return True, reason
    if not metadata.get("expected_skip"):
        return False, ""
    reason = str(metadata.get("expected_skip_reason") or metadata.get("description") or "")
    return True, reason


@dataclass
class EvalSummaryRow:
    name: str
    area: str = ""
    pass_count: int = 0
    run_count: int = 0
    pass_rate: float = 0.0
    flaky: bool = False
    outcome_consistent: bool = True
    tool_sequence_variance: float = 0.0
    tool_sequences: list[list[str]] = field(default_factory=list)
    skipped: bool = False
    unsupported: bool = False
    last_reason: str = ""
    p50_latency_s: float = 0.0
    p95_latency_s: float = 0.0
    latencies_s: list[float] = field(default_factory=list)
    trace_ids: list[str] = field(default_factory=list)
    """Local trace id per run (HEA-77); `hearth-daemon traces --db <TRACES_DB> --id <id>`."""


def _trace_id_of(case: ReportCase) -> str:
    out = case.output
    if isinstance(out, dict):
        return str(out.get("trace_id") or "")
    return str(getattr(out, "trace_id", "") or "")


def _case_passed(case: ReportCase) -> bool:
    if case.evaluator_failures:
        return False
    if not case.assertions:
        return True
    return all(a.value for a in case.assertions.values())


def _case_area(metadata: Any) -> str:
    if isinstance(metadata, dict):
        return str(metadata.get("area") or "")
    return ""


def summarize_report(
    report: EvaluationReport,
    *,
    min_passes: int | None = None,
    repeat: int,
    min_pass_rate: float = DEFAULT_PER_CASE_MIN_PASS_RATE,
) -> tuple[list[EvalSummaryRow], int, int, RunMetrics]:
    if min_passes is None:
        min_passes = min_passes_for_repeat(repeat, min_pass_rate=min_pass_rate)
    groups = report.case_groups()
    rows: list[EvalSummaryRow] = []
    failed = 0
    total = 0
    all_latencies: list[float] = []
    if groups is not None:
        for group in groups:
            run_count = len(group.runs) + len(group.failures)
            pass_flags = [_case_passed(r) for r in group.runs]
            pass_flags.extend([False] * len(group.failures))
            passed = sum(1 for ok in pass_flags if ok)
            oc = outcome_consistent(pass_flags)
            flaky = repeat > 1 and not oc
            sequences = [tuple(tools_from_run(r)) for r in group.runs]
            seq_var = tool_sequence_variance(sequences)
            if passed < min_passes:
                failed += 1
            reason = ""
            for r in group.runs:
                if not _case_passed(r):
                    for name, assertion in r.assertions.items():
                        if assertion.value is False:
                            reason = f"{name}: {getattr(assertion, 'reason', '')}"
                            break
            if not reason and group.failures:
                reason = group.failures[-1].error_message or "case raised"
            latencies = [r.task_duration for r in group.runs]
            all_latencies.extend(latencies)
            rows.append(
                EvalSummaryRow(
                    name=group.name,
                    area=_case_area(group.metadata),
                    pass_count=passed,
                    run_count=run_count,
                    pass_rate=passed / max(1, run_count),
                    flaky=flaky,
                    outcome_consistent=oc,
                    tool_sequence_variance=seq_var,
                    tool_sequences=[list(s) for s in sequences],
                    last_reason=reason,
                    p50_latency_s=_percentile(latencies, 50),
                    p95_latency_s=_percentile(latencies, 95),
                    latencies_s=latencies,
                    trace_ids=[_trace_id_of(r) for r in group.runs],
                )
            )
            total += 1
        metrics = RunMetrics(peak_memory_mb=peak_rss_mb(), latencies_s=all_latencies)
        return rows, total - failed, total, metrics

    for failure in report.failures:
        total += 1
        failed += 1
        rows.append(
            EvalSummaryRow(
                name=failure.name or "?",
                area=_case_area(failure.metadata),
                pass_count=0,
                run_count=1,
                pass_rate=0.0,
                flaky=False,
                outcome_consistent=False,
                last_reason=failure.error_message or "case raised",
            )
        )
    for case in report.cases:
        total += 1
        ok = _case_passed(case)
        if not ok:
            failed += 1
        reason = ""
        if not ok:
            for name, assertion in case.assertions.items():
                if assertion.value is False:
                    reason = f"{name}: {getattr(assertion, 'reason', '')}"
                    break
        all_latencies.append(case.task_duration)
        tools = tools_from_run(case)
        rows.append(
            EvalSummaryRow(
                name=case.name or "?",
                area=_case_area(case.metadata),
                pass_count=1 if ok else 0,
                run_count=1,
                pass_rate=1.0 if ok else 0.0,
                flaky=False,
                outcome_consistent=True,
                tool_sequence_variance=0.0,
                tool_sequences=[tools],
                last_reason=reason,
                p50_latency_s=case.task_duration,
                p95_latency_s=case.task_duration,
                latencies_s=[case.task_duration],
                trace_ids=[_trace_id_of(case)],
            )
        )
    metrics = RunMetrics(peak_memory_mb=peak_rss_mb(), latencies_s=all_latencies)
    return rows, total - failed, total, metrics


async def evaluate_dataset(
    dataset: Dataset,
    config: EvalRunConfig,
    *,
    repeat: int = 1,
    case_filter: set[str] | None = None,
    progress: bool = False,
    on_case_done: Callable[[EvalSummaryRow], None] | None = None,
) -> tuple[EvaluationReport, list[EvalSummaryRow], int, int, RunMetrics]:
    runtime = EvalRuntime(config)

    async def task(raw_inputs: Any) -> dict[str, Any]:
        case_name = _current_case.get() or "unnamed"
        parsed = _parse_inputs(raw_inputs)
        out = await _run_case_inputs(runtime, parsed, case_name)
        return output_to_dict(out)

    skip_rows: list[EvalSummaryRow] = []
    gap_rows: list[EvalSummaryRow] = []

    async def _run() -> EvaluationReport:
        filtered = dataset
        if case_filter:
            cases = [c for c in dataset.cases if c.name in case_filter]
            filtered = dataset.model_copy(update={"cases": cases})
        runnable_cases = []
        for case in filtered.cases:
            skip, reason = expected_skip_from_metadata(case.metadata)
            if skip:
                skip_rows.append(
                    EvalSummaryRow(
                        name=case.name or "?",
                        area=_case_area(case.metadata),
                        pass_count=repeat,
                        run_count=repeat,
                        pass_rate=1.0,
                        flaky=False,
                        skipped=True,
                        last_reason=f"SKIP: {reason}" if reason else "SKIP: expected on main",
                    )
                )
                continue
            if config.engine == "nb":
                from hearth_daemon.eval.nb_engine_support import nb_engine_gap_reason

                gap_reason = nb_engine_gap_reason(
                    case_inputs=case.inputs,
                    case_metadata=case.metadata,
                    config=config,
                )
                if gap_reason:
                    gap_rows.append(
                        EvalSummaryRow(
                            name=case.name or "?",
                            area=_case_area(case.metadata),
                            pass_count=0,
                            run_count=repeat,
                            pass_rate=0.0,
                            flaky=False,
                            unsupported=True,
                            last_reason=f"UNSUPPORTED: {gap_reason}",
                        )
                    )
                    continue
            runnable_cases.append(case)
        filtered = filtered.model_copy(update={"cases": runnable_cases})
        if not runnable_cases:
            return EvaluationReport(name="hearth-eval-skipped-only", cases=[], failures=[])
        return await filtered.evaluate(
            task,
            progress=progress,
            repeat=repeat,
            lifecycle=HearthEvalLifecycle,
            task_timeout=config.case_timeout_sec,
            max_concurrency=1,
        )

    try:
        report = await asyncio.wait_for(_run(), timeout=config.run_timeout_sec)
    finally:
        runtime.close()

    rows, passed, total, metrics = summarize_report(report, repeat=repeat)
    if gap_rows:
        rows = gap_rows + rows
        total += len(gap_rows)
    if skip_rows:
        rows = skip_rows + rows
        passed += len(skip_rows)
        total += len(skip_rows)
    if on_case_done:
        for row in rows:
            on_case_done(row)
    return report, rows, passed, total, metrics


@asynccontextmanager
async def eval_workdir(prefix: str = "hearth-eval-"):
    work = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
    try:
        yield work
    finally:
        pass


# --- Legacy API (unit tests) ---

from hearth_daemon.eval.cases import EvalCase, check_expectation  # noqa: E402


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
    cases = cases or []
    results: list[EvalCaseResult] = []
    work = (temp_dir or Path(tempfile.mkdtemp(prefix="hearth-eval-"))).resolve()
    config = EvalRunConfig(
        settings=settings,
        work_dir=work,
        with_poisoned_history=with_poisoned_history,
        case_timeout_sec=CASE_TIMEOUT_SEC,
    )
    runtime = EvalRuntime(config)
    import time

    try:
        for case in cases:
            chat_id = runtime.reset_case(case.name)
            start = time.perf_counter()
            try:
                out = await runtime.run_turn(chat_id, case.prompt)
                if out.timed_out:
                    row = EvalCaseResult(
                        case=case,
                        ok=False,
                        reason="timeout",
                        reply=out.reply,
                        latency_s=time.perf_counter() - start,
                        tools_invoked=out.tools_invoked,
                    )
                else:
                    ok, reason = check_expectation(
                        case,
                        out.reply,
                        model_name=settings.ollama_model,
                        tool_names_used=out.tools_invoked,
                        memory=runtime.memory,
                        pattern_preference_saved=out.pattern_preference_saved,
                    )
                    row = EvalCaseResult(
                        case=case,
                        ok=ok,
                        reason=reason,
                        reply=out.reply,
                        latency_s=time.perf_counter() - start,
                        tools_invoked=out.tools_invoked,
                    )
            except asyncio.TimeoutError:
                row = EvalCaseResult(
                    case=case,
                    ok=False,
                    reason="timeout",
                    reply="(timeout)",
                    latency_s=time.perf_counter() - start,
                    tools_invoked=[],
                )
            results.append(row)
            if on_case_done is not None:
                on_case_done(row)
    finally:
        runtime.close()
    return results