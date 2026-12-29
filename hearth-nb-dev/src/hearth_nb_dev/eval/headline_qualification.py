"""HEA-215: optional JSON export of local headline-set qualification evidence."""

from __future__ import annotations

import hashlib
import json
import subprocess
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Mapping
from unittest.mock import patch

SCHEMA_ID = "hea-215-headline-qualification/1"
QUALIFICATION_REPEAT = 5
PILOT_TIMEZONE_SUITE = "evals/reliability-everyday.yaml"
PILOT_TIMEZONE_CASES = (
    "hea79-timezone-pt-london",
    "hea79-dst-gap",
    "hea79-ambiguous-ist",
)

_SETUP_METADATA_SKIP = frozenset({"description", "source", "area"})


def sha256_digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def fixture_settings(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(metadata, dict):
        return {}
    return {k: v for k, v in metadata.items() if k not in _SETUP_METADATA_SKIP}


def stimulus_digest(
    *,
    channel: str,
    metadata: Mapping[str, Any] | None,
    inputs: Mapping[str, Any] | None,
) -> str:
    inputs_copy = dict(inputs or {})
    prompt = inputs_copy.pop("prompt", "")
    setup = fixture_settings(metadata)
    return sha256_digest([channel, setup, inputs_copy, prompt])


def outcome_digest(
    *,
    suite_evaluators: object,
    case_evaluators: object,
    expected_output: object,
) -> str:
    return sha256_digest([suite_evaluators, case_evaluators, expected_output])


def planned_provider(*, suite_rel: str, case_name: str, metadata: Mapping[str, Any] | None) -> str:
    meta = metadata if isinstance(metadata, dict) else {}
    if suite_rel == PILOT_TIMEZONE_SUITE or case_name.startswith("hea409-"):
        return "deterministic"
    if meta.get("nb_recorded_reply"):
        return "recorded"
    return "unknown"


@contextmanager
def observe_headline_attempts():
    """Collect graded outcomes before pydantic-evals assembles the suite report."""
    from pydantic_evals import dataset
    from pydantic_evals.reporting import EvaluationReport, ReportCaseFailure

    from hearth_nb import eval_recorded_reply
    from hearth_nb.app import HearthOllamaProvider
    from hearth_nb.tracing_hook import TracingHook
    from hearth_nb_dev.eval import nb_mock_replay

    report = EvaluationReport(name="headline qualification progress", cases=[], failures=[])
    provenance: dict[str, tuple[str, str]] = {}
    active = ContextVar("headline_attempt_evidence", default=None)
    run_case = dataset._run_task_and_evaluators
    next_reply = eval_recorded_reply.next_eval_llm_response
    finalize_mock = nb_mock_replay._nb_finalize_mock_reply
    build_request = HearthOllamaProvider._build_kwargs
    record_tool = TracingHook.record_deterministic_tool

    def record(provider: str, kind: str) -> None:
        if (evidence := active.get()) is not None:
            evidence[provider] = kind

    def observe_reply():
        reply = next_reply()
        if reply is not None:
            record("recorded", "recorded_replay")
        return reply

    async def observe_mock(*args, **kwargs):
        result = await finalize_mock(*args, **kwargs)
        record("recorded", "recorded_replay")
        return result

    def observe_request(*args, **kwargs):
        request = build_request(*args, **kwargs)
        record("ollama", "inference")
        return request

    def observe_tool(*args, **kwargs):
        record_tool(*args, **kwargs)
        record("deterministic", "deterministic")

    async def observe_case(*args, **kwargs):
        evidence = {}
        token = active.set(evidence)
        try:
            result = await run_case(*args, **kwargs)
        finally:
            active.reset(token)
        if isinstance(result, ReportCaseFailure):
            report.failures.append(result)
        else:
            report.cases.append(result)
        # A provider that participated takes precedence over deterministic tools.
        for provider in ("recorded", "ollama", "deterministic"):
            if provider in evidence:
                provenance[result.name] = (provider, evidence[provider])
                break
        return result

    with (
        patch.object(dataset, "_run_task_and_evaluators", observe_case),
        patch.object(eval_recorded_reply, "next_eval_llm_response", observe_reply),
        patch.object(nb_mock_replay, "_nb_finalize_mock_reply", observe_mock),
        patch.object(HearthOllamaProvider, "_build_kwargs", observe_request),
        patch.object(TracingHook, "record_deterministic_tool", observe_tool),
    ):
        yield report, provenance


def _provenance(run: Any, tools: list[str]) -> tuple[str, str]:
    if "everyday" in tools:
        return "deterministic", "deterministic"
    if provider := run.attributes.get("provider"):
        return str(provider), "inference"
    return "unknown", "unknown"


def _resolve_revision(repo_root: Path) -> str:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return out.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return ""


def _suite_rel(path: Path, repo_root: Path) -> str:
    try:
        return str(path.resolve().relative_to(repo_root.resolve()))
    except ValueError:
        return path.name


def _attempt_records(
    report: Any,
    *,
    case_name: str,
    repeat: int,
    disposition: str,
    provenance: Mapping[str, tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    from hearth_daemon.eval.reliability import tools_from_run
    from hearth_daemon.eval.runner import _case_passed, _trace_id_of

    runs = {run.name: run for run in report.cases} if report is not None else {}
    failures = {failure.name: failure for failure in report.failures} if report is not None else {}
    attempts = []
    observed = provenance or {}
    for index in range(1, repeat + 1):
        name = f"{case_name} [{index}/{repeat}]" if repeat > 1 else case_name
        attempt = {
            "index": index,
            "outcome": "unobserved" if disposition in {"scored", "incomplete"} else disposition,
            "passed": None,
            "trace_id": "",
            "tools": [],
            "observed_provider": "unknown",
            "evidence_kind": "unknown",
        }
        if name in runs:
            run = runs[name]
            tools = tools_from_run(run)
            provider, evidence = observed[name] if name in observed else _provenance(run, tools)
            attempt.update(
                outcome="completed",
                passed=_case_passed(run),
                trace_id=_trace_id_of(run),
                tools=tools,
                observed_provider=provider,
                evidence_kind=evidence,
            )
        elif name in failures:
            provider, evidence = observed.get(name, ("unknown", "unknown"))
            attempt.update(
                outcome="error",
                passed=False,
                error=failures[name].error_message or "case raised",
                observed_provider=provider,
                evidence_kind=evidence,
            )
        attempts.append(attempt)
    return attempts


def _disposition(row: Any | None, *, exists: bool, repeat: int) -> str:
    if row is None:
        return "incomplete" if exists else "missing"
    if row.skipped:
        return "skipped"
    if row.unsupported:
        return "unsupported"
    if row.run_count < repeat:
        return "incomplete"
    return "scored"


def build_headline_qualification_document(
    *,
    suite_path: Path,
    repo_root: Path,
    report: Any,
    rows: list[Any],
    repeat: int,
    seed: int,
    model: str,
    ollama_num_ctx: int | None,
    mock: bool,
    case_names: list[str],
    raw_suite: Mapping[str, Any],
    case_specs: Mapping[str, Mapping[str, Any]],
    provenance: Mapping[str, tuple[str, str]] | None = None,
) -> dict[str, Any]:
    from hearth_daemon.eval.runner import EvalSummaryRow
    from hearth_nb_dev.eval.reliability_report import _group

    suite_rel = _suite_rel(suite_path, repo_root)
    by_row = {row.name: row for row in rows}
    suite_evaluators = raw_suite.get("evaluators")
    cases_out: list[dict[str, Any]] = []
    for name in case_names:
        spec = case_specs.get(name, {})
        meta = spec.get("metadata") if isinstance(spec.get("metadata"), dict) else {}
        inputs = spec.get("inputs") if isinstance(spec.get("inputs"), dict) else {}
        channel = str(meta.get("channel") or "local")
        row = by_row.get(name)
        disposition = _disposition(row, exists=name in case_specs, repeat=repeat)
        attempts = _attempt_records(
            report, case_name=name, repeat=repeat, disposition=disposition, provenance=provenance
        )
        run_count = sum(attempt["passed"] is not None for attempt in attempts)
        if disposition == "scored" and run_count < repeat:
            disposition = "incomplete"
        sti = stimulus_digest(channel=channel, metadata=meta, inputs=inputs)
        out_d = outcome_digest(
            suite_evaluators=suite_evaluators,
            case_evaluators=spec.get("evaluators"),
            expected_output=spec.get("expected_output"),
        )
        cases_out.append(
            {
                "suite": suite_rel,
                "case": name,
                "channel": channel,
                "cohort": _group(
                    EvalSummaryRow(name, area=str(meta.get("area") or ""))
                ),
                "planned_provider": planned_provider(
                    suite_rel=suite_rel, case_name=name, metadata=meta
                ),
                "disposition": disposition,
                "qualification": "unscored",
                "stimulus_digest": sti,
                "outcome_digest": out_d,
                "fixture_settings": fixture_settings(meta),
                "input_fixture_settings": {key: value for key, value in inputs.items() if key != "prompt"},
                "pass_count": sum(attempt["passed"] is True for attempt in attempts),
                "run_count": run_count,
                "attempts": attempts,
                "last_reason": row.last_reason if row else (
                    "case not present in suite" if disposition == "missing" else "no attempt results"
                ),
            }
        )
    return {
        "schema": SCHEMA_ID,
        "ticket": "HEA-215",
        "revision": _resolve_revision(repo_root),
        "suite": suite_rel,
        "repeat": repeat,
        "seed": seed,
        "model": model,
        "ollama_num_ctx": ollama_num_ctx,
        "mock": mock,
        "pilot_timezone_cases": list(PILOT_TIMEZONE_CASES),
        "cases": cases_out,
    }


def write_headline_qualification_export(
    path: Path, document: Mapping[str, Any], *, protected_paths: tuple[Path, ...] = ()
) -> None:
    resolved = path.resolve()
    for protected in protected_paths:
        if resolved == protected.resolve() or (
            path.exists() and protected.exists() and path.samefile(protected)
        ):
            raise ValueError(f"export path aliases eval input {protected}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
