"""Opt-in HEA-215 evidence from the developer eval CLI."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from unittest.mock import patch

import yaml

QUALIFICATION_REPEAT = 5
REPO_ROOT = Path(__file__).resolve().parents[4]


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


@contextmanager
def observe_headline_attempts():
    """Keep graded attempts even if the suite never assembles its final report."""
    import httpx
    from pydantic_evals import dataset
    from pydantic_evals.reporting import EvaluationReport, ReportCaseFailure

    from hearth_nb import eval_recorded_reply
    from hearth_nb.app import HearthOllamaProvider
    from hearth_nb.tracing_hook import TracingHook
    from hearth_nb_dev.eval import nb_mock_replay

    report = EvaluationReport(name="headline qualification progress", cases=[], failures=[])
    provenance = {}
    active = ContextVar("headline_attempt_providers", default=None)
    run_case = dataset._run_task_and_evaluators
    next_reply = eval_recorded_reply.next_eval_llm_response
    finalize_mock = nb_mock_replay._nb_finalize_mock_reply
    parse_response = HearthOllamaProvider._parse
    stream = HearthOllamaProvider._ChatStreamAccumulator
    add_chunk = stream.add
    record_tool = TracingHook.record_deterministic_tool
    post = httpx.AsyncClient.post

    def record(provider):
        if (providers := active.get()) is not None:
            providers.add(provider)

    def observe_reply():
        reply = next_reply()
        if reply is not None:
            record("recorded")
        return reply

    async def observe_mock(*args, **kwargs):
        result = await finalize_mock(*args, **kwargs)
        record("recorded")
        return result

    def record_completion(response):
        # The repository's fake Ollama marks completions and stream chunks alike.
        if response_id := getattr(response, "id", None):
            record("recorded" if response_id == "chatcmpl-hermetic" else "ollama")

    def observe_response(provider, response):
        result = parse_response(provider, response)
        record_completion(response)
        return result

    def observe_chunk(accumulator, chunk):
        add_chunk(accumulator, chunk)
        if issubclass(accumulator._parser, HearthOllamaProvider):
            record_completion(chunk)

    async def observe_native_chat(client, url, **kwargs):
        response = await post(client, url, **kwargs)
        if active.get() is not None and response.is_success and response.url.path == "/api/chat":
            try:
                created_at = response.json().get("created_at")
            except (AttributeError, ValueError):
                created_at = None
            # The eval fixture uses an epoch timestamp for native chat replies.
            record("recorded_native_chat" if created_at == "1970-01-01T00:00:00Z" else "ollama_native_chat")
        return response

    def observe_tool(*args, **kwargs):
        record_tool(*args, **kwargs)
        record("deterministic")

    async def observe_case(task, case, report_case_name, *args, **kwargs):
        providers = set()
        provenance[report_case_name] = providers
        token = active.set(providers)
        try:
            result = await run_case(task, case, report_case_name, *args, **kwargs)
        finally:
            active.reset(token)
        if isinstance(result, ReportCaseFailure):
            report.failures.append(result)
        else:
            report.cases.append(result)
        return result

    with (
        patch.object(dataset, "_run_task_and_evaluators", observe_case),
        patch.object(eval_recorded_reply, "next_eval_llm_response", observe_reply),
        patch.object(nb_mock_replay, "_nb_finalize_mock_reply", observe_mock),
        patch.object(HearthOllamaProvider, "_parse", observe_response),
        patch.object(stream, "add", observe_chunk),
        patch.object(httpx.AsyncClient, "post", observe_native_chat),
        patch.object(TracingHook, "record_deterministic_tool", observe_tool),
    ):
        yield report, provenance


def _attempt_records(report, provenance, case_name, disposition):
    from hearth_daemon.eval.reliability import tools_from_run
    from hearth_daemon.eval.runner import _case_passed, _trace_id_of

    runs = {run.name: run for run in report.cases} if report else {}
    failures = {failure.name: failure for failure in report.failures} if report else {}
    attempts = []
    for index in range(1, QUALIFICATION_REPEAT + 1):
        name = f"{case_name} [{index}/{QUALIFICATION_REPEAT}]"
        attempt = {
            "index": index,
            "outcome": "unobserved" if disposition == "incomplete" else disposition,
            "passed": None,
            "trace_id": "",
            "tools": [],
        }
        sources = set(provenance.get(name, ()))
        if run := runs.get(name):
            tools = tools_from_run(run)
            if observed := run.attributes.get("provider"):
                sources.add(str(observed))
            if "everyday" in tools:
                sources.add("deterministic")
            attempt.update(
                outcome="completed",
                passed=_case_passed(run),
                trace_id=_trace_id_of(run),
                tools=tools,
            )
        elif failure := failures.get(name):
            attempt.update(outcome="error", passed=False, error=failure.error_message)
        attempt["observed_sources"] = sorted(sources)
        attempt["observed_provider"] = (
            next(iter(sources)) if len(sources) == 1 else "mixed" if sources else "unknown"
        )
        attempt["evidence_kind"] = (
            "inference" if sources & {"ollama", "ollama_native_chat"}
            else "recorded_replay" if sources & {"recorded", "recorded_native_chat"}
            else "deterministic" if "deterministic" in sources else "unknown"
        )
        attempts.append(attempt)
    return attempts


def _nonrunning_rows(dataset, selected, config):
    from hearth_daemon.eval.nb_engine_support import nb_engine_gap_reason
    from hearth_daemon.eval.runner import EvalSummaryRow, expected_skip_from_metadata

    for case in dataset.cases:
        if case.name not in selected:
            continue
        skip, reason = expected_skip_from_metadata(case.metadata)
        if skip:
            yield EvalSummaryRow(case.name, skipped=True, last_reason=reason)
        elif gap := nb_engine_gap_reason(
            case_inputs=case.inputs, case_metadata=case.metadata, config=config
        ):
            yield EvalSummaryRow(case.name, unsupported=True, last_reason=gap)


def build_headline_qualification_document(
    suite_path, args, settings, selected, report, rows, provenance, *, suite_text, revision, repo_root=REPO_ROOT
):
    from hearth_daemon.eval.runner import EvalSummaryRow
    from hearth_nb_dev.eval.reliability_report import _group

    suite_path = suite_path.resolve()
    suite = str(suite_path)
    if suite_path.is_relative_to(repo_root):
        suite = suite_path.relative_to(repo_root).as_posix()
    raw = yaml.safe_load(suite_text)
    specs = {case.get("name"): case for case in raw["cases"]}
    by_name = {row.name: row for row in rows}
    cases = []
    for name in sorted(selected):
        spec = specs.get(name, {})
        meta = spec.get("metadata") or {}
        inputs = dict(spec.get("inputs") or {})
        prompt = inputs.pop("prompt", "")
        fixtures = {k: v for k, v in meta.items() if k not in {"description", "source", "area"}}
        channel = meta.get("channel", "local")
        row = by_name.get(name)
        disposition = "incomplete"
        if row and row.skipped:
            disposition = "skipped"
        elif row and row.unsupported:
            disposition = "unsupported"
        elif name not in specs:
            disposition = "missing"
        attempts = _attempt_records(report, provenance, name, disposition)
        run_count = sum(attempt["passed"] is not None for attempt in attempts)
        if disposition == "incomplete" and run_count == QUALIFICATION_REPEAT:
            disposition = "scored"
        planned = "unknown"
        if suite == "evals/reliability-everyday.yaml" or name.startswith("hea409-"):
            planned = "deterministic"
        elif meta.get("nb_recorded_reply"):
            planned = "recorded"
        outcome = [raw.get("evaluators"), spec.get("evaluators"), spec.get("expected_output")]
        cases.append(
            {
                "suite": suite,
                "case": name,
                "channel": channel,
                "cohort": _group(EvalSummaryRow(name, area=meta.get("area") or "")),
                "planned_provider": planned,
                "qualification": "unscored",
                "disposition": disposition,
                "fixture_settings": fixtures,
                "input_fixture_settings": inputs,
                "stimulus_digest": _digest([channel, fixtures, inputs, prompt]),
                "outcome_digest": _digest(outcome),
                "pass_count": sum(attempt["passed"] is True for attempt in attempts),
                "run_count": run_count,
                "attempts": attempts,
                "last_reason": row.last_reason if row else "",
            }
        )
    return {
        "schema": "hea-215-headline-qualification/1",
        "ticket": "HEA-215",
        "revision": revision,
        "suite": suite,
        "repeat": QUALIFICATION_REPEAT,
        "seed": args.seed,
        "model": settings.ollama_model,
        "ollama_num_ctx": settings.ollama_num_ctx,
        "mock": args.mock,
        "run_fixture_settings": {
            "with_poisoned_history": args.with_history_from_fixture,
            "HEARTH_NB_EXPLICIT_WEB_SEARCH_ENABLED": os.getenv("HEARTH_NB_EXPLICIT_WEB_SEARCH_ENABLED"),
            "HEARTH_WEB_RESEARCH_ENABLED": os.getenv("HEARTH_WEB_RESEARCH_ENABLED"),
            "HEARTH_EVAL_HERMETIC_ONLY": os.getenv("HEARTH_EVAL_HERMETIC_ONLY"),
            "HEARTH_NB_EVERYDAY_ENABLED": os.getenv("HEARTH_NB_EVERYDAY_ENABLED"),
            "HEARTH_INTENT_ROUTER": os.getenv("HEARTH_INTENT_ROUTER"),
        },
        "cases": cases,
    }


def write_headline_qualification_export(path, document):
    payload = json.dumps(document, indent=2, sort_keys=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as out:
        out.write(payload + "\n")


@contextmanager
def install_headline_qualification_export(export_path: Path):
    import hearth_daemon.eval.__main__ as dm

    run_main = dm._async_main

    async def async_with_export(args):
        evaluate = dm.evaluate_dataset
        make_settings = dm.Settings
        make_config = dm.EvalRunConfig
        settings = None
        run_config = None
        evidence = None

        def capture_settings(*args, **kwargs):
            nonlocal settings
            settings = make_settings(*args, **kwargs)
            return settings

        def capture_config(*args, **kwargs):
            nonlocal run_config
            run_config = make_config(*args, **kwargs)
            return run_config

        async def evaluate_with_export(dataset, config, *, repeat=1, case_filter=None, **kwargs):
            nonlocal evidence
            if repeat != QUALIFICATION_REPEAT:
                print(
                    f"HEADLINE_QUALIFICATION_EXPORT: requires {QUALIFICATION_REPEAT} repeats",
                    file=sys.stderr,
                )
                return await evaluate(dataset, config, repeat=repeat, case_filter=case_filter, **kwargs)
            selected = case_filter or {case.name for case in dataset.cases if case.name}
            with observe_headline_attempts() as (partial, provenance):
                try:
                    result = await evaluate(
                        dataset, config, repeat=repeat, case_filter=case_filter, **kwargs
                    )
                except asyncio.TimeoutError:
                    rows = list(_nonrunning_rows(dataset, selected, config))
                    evidence = (selected, partial, rows, provenance)
                    raise
            evidence = (selected, result[0], result[1], provenance)
            return result

        snapshot = None
        snapshot_error = None
        try:
            suite_path = dm._resolve_dataset(args)
            snapshot = (
                suite_path,
                suite_path.read_text(encoding="utf-8"),
                subprocess.check_output(
                    ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"], text=True
                ).strip(),
            )
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
            snapshot_error = exc
        with (
            patch.object(dm, "Settings", capture_settings),
            patch.object(dm, "EvalRunConfig", capture_config),
            patch.object(dm, "evaluate_dataset", evaluate_with_export),
        ):
            status = await run_main(args)
        if snapshot_error is not None:
            print(f"HEADLINE_QUALIFICATION_EXPORT: {snapshot_error}", file=sys.stderr)
            return status
        if evidence is None and (status != 2 or run_config is None or not args.cases):
            return status
        try:
            suite_path, suite_text, revision = snapshot
            baseline = dm.resolve_baseline_arg(args.baseline, suite_path)
            if args.gate and baseline == dm.BASELINE_PATH:
                baseline = dm.resolve_baseline_path(suite_path, None)
            if export_path.resolve() == baseline.resolve():
                raise ValueError(f"export destination resolves to the eval baseline: {baseline}")
            if evidence is None:
                # The CLI rejects unknown names before entering the runner.
                repeat = args.repeat
                if repeat is None and (args.v2 or args.gate or suite_path.name == "v2.yaml"):
                    repeat = dm.DEFAULT_REPEAT_V2
                selected = set(args.cases)
                dataset = dm.load_dataset(suite_path)
                known = {case.name for case in dataset.cases}
                if repeat != QUALIFICATION_REPEAT or selected <= known:
                    return status
                rows = list(_nonrunning_rows(dataset, selected, run_config))
                evidence = (selected, None, rows, {})
            document = build_headline_qualification_document(
                suite_path, args, settings, *evidence, suite_text=suite_text, revision=revision
            )
            write_headline_qualification_export(export_path, document)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError, yaml.YAMLError) as exc:
            print(f"HEADLINE_QUALIFICATION_EXPORT: {exc}", file=sys.stderr)
        else:
            print(f"HEADLINE_QUALIFICATION_EXPORT: wrote {export_path}", flush=True)
        return status

    with patch.object(dm, "_async_main", async_with_export):
        yield
