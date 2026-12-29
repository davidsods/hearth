"""HEA-215: optional JSON export of local headline-set qualification evidence."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any, Mapping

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


def _provenance(run: Any, tools: list[str], mock: bool) -> tuple[str, str]:
    if "everyday" in tools:
        return "deterministic", "deterministic"
    meta = run.metadata or {}
    if meta.get("nb_recorded_reply") and (mock or not meta.get("nb_mock_only_recorded_reply")):
        return "recorded", "recorded_replay"
    if mock:
        return "test_model", "test_model"
    return str(run.attributes.get("provider") or "unknown"), "inference"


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
    mock: bool,
) -> list[dict[str, Any]]:
    from hearth_daemon.eval.reliability import tools_from_run
    from hearth_daemon.eval.runner import _case_passed, _trace_id_of

    runs = {run.name: run for run in report.cases} if report is not None else {}
    failures = {failure.name: failure for failure in report.failures} if report is not None else {}
    attempts = []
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
            provider, evidence = _provenance(run, tools, mock)
            attempt.update(
                outcome="completed",
                passed=_case_passed(run),
                trace_id=_trace_id_of(run),
                tools=tools,
                observed_provider=provider,
                evidence_kind=evidence,
            )
        elif name in failures:
            attempt.update(
                outcome="error",
                passed=False,
                error=failures[name].error_message or "case raised",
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
            report, case_name=name, repeat=repeat, disposition=disposition, mock=mock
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


def write_headline_qualification_export(path: Path, document: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
