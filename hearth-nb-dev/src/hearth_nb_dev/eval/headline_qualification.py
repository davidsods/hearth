"""HEA-215: optional JSON export of local headline-set qualification evidence."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any, Mapping

from hearth_daemon.eval.reliability import tools_from_run
from hearth_daemon.eval.runner import EvalSummaryRow
from hearth_nb_dev.eval.reliability_report import _group

EVERYDAY_PATH_MARKER = "everyday"
from pydantic_evals.reporting import EvaluationReport, ReportCase

SCHEMA_ID = "hea-215-headline-qualification/1"
QUALIFICATION_REPEAT = 5
PILOT_TIMEZONE_SUITE = "evals/reliability-everyday.yaml"
PILOT_TIMEZONE_CASES = (
    "hea79-timezone-pt-london",
    "hea79-dst-gap",
    "hea79-ambiguous-ist",
)

_SETUP_METADATA_SKIP = frozenset({"description", "source", "area"})


def _case_passed(case: ReportCase) -> bool:
    if case.evaluator_failures:
        return False
    if not case.assertions:
        return True
    return all(a.value for a in case.assertions.values())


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


def observe_attempt_provenance(
    *,
    metadata: Mapping[str, Any] | None,
    tools: list[str],
    mock: bool,
) -> tuple[str, str]:
    """Return (observed_provider, evidence_kind)."""
    if mock:
        return "test_model", "test_model"
    meta = metadata if isinstance(metadata, dict) else {}
    if meta.get("nb_recorded_reply"):
        return "recorded", "recorded_replay"
    if EVERYDAY_PATH_MARKER in tools:
        return "deterministic", "deterministic"
    if tools:
        return "inference", "inference"
    return "unknown", "inference"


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


def _row_by_name(rows: list[EvalSummaryRow]) -> dict[str, EvalSummaryRow]:
    return {row.name: row for row in rows}


def _attempt_records(
    report: EvaluationReport,
    *,
    case_name: str,
    repeat: int,
    metadata: Mapping[str, Any] | None,
    mock: bool,
) -> list[dict[str, Any]]:
    groups = report.case_groups() or []
    for group in groups:
        if group.name != case_name:
            continue
        attempts: list[dict[str, Any]] = []
        for index, run in enumerate(group.runs, start=1):
            tools = tools_from_run(run)
            provider, evidence = observe_attempt_provenance(
                metadata=metadata, tools=tools, mock=mock
            )
            attempts.append(
                {
                    "index": index,
                    "outcome": "completed",
                    "passed": _case_passed(run),
                    "trace_id": str(
                        (run.output or {}).get("trace_id", "")
                        if isinstance(run.output, dict)
                        else getattr(run.output, "trace_id", "") or ""
                    ),
                    "tools": tools,
                    "observed_provider": provider,
                    "evidence_kind": evidence,
                }
            )
        for index, failure in enumerate(group.failures, start=len(attempts) + 1):
            attempts.append(
                {
                    "index": index,
                    "outcome": "error",
                    "passed": False,
                    "error": failure.error_message or "case raised",
                    "trace_id": "",
                    "tools": [],
                    "observed_provider": "unknown",
                    "evidence_kind": "inference",
                }
            )
        while len(attempts) < repeat:
            attempts.append(
                {
                    "index": len(attempts) + 1,
                    "outcome": "not_run",
                    "passed": None,
                    "trace_id": "",
                    "tools": [],
                    "observed_provider": "unknown",
                    "evidence_kind": "unknown",
                }
            )
        return attempts[:repeat]
    return [
        {
            "index": i,
            "outcome": "missing",
            "passed": None,
            "trace_id": "",
            "tools": [],
            "observed_provider": "unknown",
            "evidence_kind": "unknown",
        }
        for i in range(1, repeat + 1)
    ]


def _disposition(row: EvalSummaryRow | None, *, repeat: int) -> str:
    if row is None:
        return "missing"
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
    report: EvaluationReport,
    rows: list[EvalSummaryRow],
    repeat: int,
    seed: int,
    model: str,
    ollama_num_ctx: int | None,
    mock: bool,
    case_names: list[str],
    raw_suite: Mapping[str, Any],
    case_specs: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    suite_rel = _suite_rel(suite_path, repo_root)
    by_row = _row_by_name(rows)
    channel_default = "local"
    suite_evaluators = raw_suite.get("evaluators")
    cases_out: list[dict[str, Any]] = []
    for name in case_names:
        spec = case_specs.get(name, {})
        meta = spec.get("metadata") if isinstance(spec.get("metadata"), dict) else {}
        inputs = spec.get("inputs") if isinstance(spec.get("inputs"), dict) else {}
        channel = str(meta.get("channel") or channel_default)
        row = by_row.get(name)
        disposition = _disposition(row, repeat=repeat)
        sti = stimulus_digest(channel=channel, metadata=meta, inputs=inputs)
        out_d = outcome_digest(
            suite_evaluators=suite_evaluators,
            case_evaluators=spec.get("evaluators"),
            expected_output=spec.get("expected_output"),
        )
        if disposition in {"skipped", "unsupported"}:
            attempts = [
                {
                    "index": i,
                    "outcome": disposition,
                    "passed": None,
                    "trace_id": "",
                    "tools": [],
                    "observed_provider": planned_provider(
                        suite_rel=suite_rel, case_name=name, metadata=meta
                    ),
                    "evidence_kind": disposition,
                }
                for i in range(1, repeat + 1)
            ]
        elif disposition == "missing":
            attempts = _attempt_records(
                report, case_name=name, repeat=repeat, metadata=meta, mock=mock
            )
        else:
            attempts = _attempt_records(
                report, case_name=name, repeat=repeat, metadata=meta, mock=mock
            )
        pass_count = row.pass_count if row is not None else 0
        run_count = row.run_count if row is not None else 0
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
                "pass_count": pass_count,
                "run_count": run_count,
                "attempts": attempts,
                "last_reason": row.last_reason if row else "case not present in eval results",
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


def pop_headline_export_path(argv: list[str]) -> tuple[list[str], Path | None]:
    """Remove ``--headline-qualification-export PATH`` from argv if present."""
    out: list[str] = []
    export: Path | None = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--headline-qualification-export":
            if i + 1 >= len(argv):
                raise SystemExit("--headline-qualification-export requires a PATH")
            export = Path(argv[i + 1])
            i += 2
            continue
        if arg.startswith("--headline-qualification-export="):
            export = Path(arg.split("=", 1)[1])
            i += 1
            continue
        out.append(arg)
        i += 1
    return out, export