"""Multi-model local bake-off harness (HEA-46)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from hearth_daemon.config import Settings
from hearth_daemon.eval.fixtures import offline_web
from hearth_daemon.eval.loader import (
    DEFAULT_DATASET,
    POISONED_DATASET,
    REPO_ROOT,
    load_dataset,
)
from hearth_daemon.eval.metrics import _percentile
from hearth_daemon.eval.ollama_metrics import (
    LLAMA32_TOOLCALL_ASSUMPTIONS,
    max_ollama_ps_mb,
    ollama_ps_snapshot,
)
from hearth_daemon.eval.reliability import (
    DEFAULT_EVAL_REPEAT,
    DEFAULT_PER_CASE_MIN_PASS_RATE,
    summarize_suite_consistency,
)
from hearth_daemon.eval.runner import EvalRunConfig, EvalSummaryRow, evaluate_dataset
from hearth_daemon.logging_setup import configure_logging
from hearth_daemon.ollama_client import check_ollama
from pydantic_ai.models.test import TestModel

TOOL_CALL_DATASET = REPO_ROOT / "evals" / "tool-call-accuracy.yaml"
DEFAULT_BASELINE_MODEL = "llama3.2"
DEFAULT_SEED = 42
DEFAULT_REPEAT = DEFAULT_EVAL_REPEAT
TOOL_ACCURACY_MARGIN = 0.05  # 5 percentage points above baseline on tool-call suite
TOOL_SUITE_PER_CASE_MIN = DEFAULT_PER_CASE_MIN_PASS_RATE

SuiteName = Literal["default", "poisoned_history", "tool_call_accuracy"]


@dataclass
class SuiteResult:
    name: SuiteName
    dataset: str
    ollama_model: str
    passed: int
    total: int
    pass_rate: float
    p50_latency_s: float
    p95_latency_s: float
    peak_memory_mb: float
    ollama_ps_peak_mb: float
    skipped_cases: list[str] = field(default_factory=list)
    case_rows: list[dict[str, Any]] = field(default_factory=list)
    outcome_consistency_rate: float = 1.0
    mean_tool_sequence_variance: float = 0.0
    flaky_cases: list[str] = field(default_factory=list)


@dataclass
class ModelBakeoffResult:
    model: str
    suites: dict[str, SuiteResult]
    tokens_per_sec: float | None = None


def _dataset_for_suite(suite: SuiteName) -> Path:
    if suite == "default":
        return DEFAULT_DATASET
    if suite == "poisoned_history":
        return POISONED_DATASET
    return TOOL_CALL_DATASET


def _suite_with_poisoned(suite: SuiteName) -> bool:
    return suite == "poisoned_history"


def _row_to_case_json(
    row: EvalSummaryRow,
    *,
    model: str,
    suite: SuiteName,
    ollama_model_configured: str,
) -> dict[str, Any]:
    return {
        "model": model,
        "ollama_model_configured": ollama_model_configured,
        "suite": suite,
        "case": row.name,
        "pass_rate": round(row.pass_rate, 4),
        "pass_count": row.pass_count,
        "run_count": row.run_count,
        "skipped": row.skipped,
        "flaky": row.flaky,
        "outcome_consistent": row.outcome_consistent,
        "tool_sequence_variance": round(row.tool_sequence_variance, 4),
        "last_reason": row.last_reason,
        "p50_latency_s": round(row.p50_latency_s, 4),
        "p95_latency_s": round(row.p95_latency_s, 4),
        "tools_check": "expected_tools" in (row.last_reason or ""),
    }


async def run_suite(
    *,
    model: str,
    suite: SuiteName,
    repeat: int,
    seed: int,
    work_parent: Path,
    mock: bool,
    emit_case_json_dir: Path | None,
) -> SuiteResult:
    ds_path = _dataset_for_suite(suite)
    dataset = load_dataset(ds_path)
    work = work_parent / model.replace(":", "_") / suite
    work.mkdir(parents=True, exist_ok=True)

    settings = Settings(
        data_dir=work / "settings-placeholder",
        ollama_model=model,
    )
    test_model = None
    if mock:
        # The default hybrid router asks Ollama about ambiguous turns (30s timeout each).
        settings = settings.model_copy(update={"intent_router_mode": "deterministic"})
        test_model = TestModel(
            custom_output_text="Hearth bakeoff mock reply.",
            call_tools=[],
            seed=seed,
        )
    else:
        await check_ollama(settings)

    run_config = EvalRunConfig(
        settings=settings,
        work_dir=work / "eval-work",
        with_poisoned_history=_suite_with_poisoned(suite),
        test_model=test_model,
        mode="full_agent",
        eval_seed=seed,
    )

    ps_before = {} if mock else ollama_ps_snapshot()
    with offline_web() if mock else contextlib.nullcontext():
        _, rows, passed, total, metrics = await evaluate_dataset(
            dataset,
            run_config,
            repeat=repeat,
            progress=False,
        )
    ps_after = {} if mock else ollama_ps_snapshot()
    ollama_peak = max(max_ollama_ps_mb(ps_before), max_ollama_ps_mb(ps_after))

    latencies = [lat for row in rows for lat in row.latencies_s if lat > 0]
    skipped = [r.name for r in rows if r.skipped]
    consistency = summarize_suite_consistency(rows=rows, repeat=repeat, seed=seed)
    case_json: list[dict[str, Any]] = []
    configured = settings.ollama_model
    for row in rows:
        case_json.append(
            _row_to_case_json(
                row,
                model=model,
                suite=suite,
                ollama_model_configured=configured,
            )
        )
        if emit_case_json_dir is not None:
            out = emit_case_json_dir / model.replace(":", "_") / suite
            out.mkdir(parents=True, exist_ok=True)
            payload = case_json[-1]
            (out / f"{row.name}.json").write_text(
                json.dumps(payload, indent=2) + "\n",
                encoding="utf-8",
            )

    return SuiteResult(
        name=suite,
        dataset=ds_path.name,
        ollama_model=configured,
        passed=passed,
        total=total,
        pass_rate=passed / max(1, total),
        p50_latency_s=_percentile(latencies, 50) if latencies else metrics.p50_latency_s,
        p95_latency_s=_percentile(latencies, 95) if latencies else metrics.p95_latency_s,
        peak_memory_mb=metrics.peak_memory_mb,
        ollama_ps_peak_mb=ollama_peak,
        skipped_cases=skipped,
        case_rows=case_json,
        outcome_consistency_rate=consistency.outcome_consistency_rate,
        mean_tool_sequence_variance=consistency.mean_tool_sequence_variance,
        flaky_cases=consistency.flaky_cases,
    )


def _tool_suite_meets_per_case_floor(tool_suite: SuiteResult | None) -> tuple[bool, list[str]]:
    if tool_suite is None:
        return False, ["tool_call_accuracy suite missing"]
    failures: list[str] = []
    for row in tool_suite.case_rows:
        if row.get("skipped"):
            continue
        rate = float(row.get("pass_rate", 0.0))
        if rate + 1e-9 < TOOL_SUITE_PER_CASE_MIN:
            failures.append(
                f"tool_call_accuracy/{row.get('case')}: pass_rate {rate:.1%} "
                f"< {TOOL_SUITE_PER_CASE_MIN:.0%} per-case floor"
            )
    return not failures, failures


def model_clearly_beats_baseline(
    candidate: ModelBakeoffResult,
    baseline: ModelBakeoffResult,
    *,
    margin: float = TOOL_ACCURACY_MARGIN,
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    ok = True
    for suite_key in ("default", "poisoned_history", "tool_call_accuracy"):
        cand = candidate.suites.get(suite_key)
        base = baseline.suites.get(suite_key)
        if cand is None or base is None:
            reasons.append(f"missing suite {suite_key!r}")
            ok = False
            continue
        if cand.pass_rate + 1e-9 < base.pass_rate:
            reasons.append(
                f"{suite_key}: pass rate {cand.pass_rate:.1%} < baseline {base.pass_rate:.1%}"
            )
            ok = False
        if cand.outcome_consistency_rate + 1e-9 < base.outcome_consistency_rate:
            reasons.append(
                f"{suite_key}: outcome consistency {cand.outcome_consistency_rate:.1%} "
                f"< baseline {base.outcome_consistency_rate:.1%}"
            )
            ok = False
    tool = candidate.suites.get("tool_call_accuracy")
    base_tool = baseline.suites.get("tool_call_accuracy")
    if tool and base_tool:
        need = base_tool.pass_rate + margin
        if tool.pass_rate + 1e-9 < need:
            reasons.append(
                f"tool_call_accuracy: {tool.pass_rate:.1%} does not exceed baseline "
                f"{base_tool.pass_rate:.1%} by margin {margin:.1%}"
            )
            ok = False
        else:
            reasons.append(
                f"tool_call_accuracy: {tool.pass_rate:.1%} beats baseline "
                f"{base_tool.pass_rate:.1%} by ≥{margin:.1%}"
            )
        per_case_ok, per_case_reasons = _tool_suite_meets_per_case_floor(tool)
        if not per_case_ok:
            ok = False
            reasons.extend(per_case_reasons)
        elif margin > 0:
            reasons.append(
                f"tool_call_accuracy: all cases ≥{TOOL_SUITE_PER_CASE_MIN:.0%} pass rate"
            )
    elif not ok:
        pass
    else:
        reasons.append("tool_call_accuracy suite missing for comparison")
        ok = False
    return ok, reasons


def format_markdown_summary(
    results: list[ModelBakeoffResult],
    *,
    baseline_model: str,
    winners: dict[str, tuple[bool, list[str]]],
) -> str:
    lines = [
        "# Hearth model bake-off",
        "",
        f"Baseline: `{baseline_model}`. "
        f"A candidate **clearly beats** `{baseline_model}` when: "
        f"(1) pass rate ≥ baseline on every suite, "
        f"(2) **outcome consistency** ≥ baseline on every suite (repeat runs), "
        f"(3) tool-call accuracy exceeds baseline by ≥{TOOL_ACCURACY_MARGIN:.0%} **and** "
        f"every tool-call case is ≥{TOOL_SUITE_PER_CASE_MIN:.0%} pass rate.",
        "",
        "| Model | Default | Poisoned | Tool accuracy | Outcome consistency | p50 turn (s) | "
        "p95 turn (s) | Ollama ps peak (MB) | Clearly beats baseline |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for res in results:
        d = res.suites["default"]
        p = res.suites["poisoned_history"]
        t = res.suites["tool_call_accuracy"]
        latencies = [d.p50_latency_s, p.p50_latency_s, t.p50_latency_s]
        p95s = [d.p95_latency_s, p.p95_latency_s, t.p95_latency_s]
        p50 = _percentile(latencies, 50)
        p95 = _percentile(p95s, 95)
        ollama_peak = max(d.ollama_ps_peak_mb, p.ollama_ps_peak_mb, t.ollama_ps_peak_mb)
        oc = (
            d.outcome_consistency_rate
            + p.outcome_consistency_rate
            + t.outcome_consistency_rate
        ) / 3.0
        beats, _ = winners.get(res.model, (False, []))
        flag = "yes" if beats else "no"
        if res.model == baseline_model:
            flag = "baseline"
        lines.append(
            f"| `{res.model}` | {d.pass_rate:.0%} | {p.pass_rate:.0%} | {t.pass_rate:.0%} | "
            f"{oc:.0%} | {p50:.2f} | {p95:.2f} | {ollama_peak:.0f} | {flag} |"
        )
    lines.extend(["", "## Llama 3.2 / shared tool-calling assumptions", ""])
    for item in LLAMA32_TOOLCALL_ASSUMPTIONS:
        lines.append(f"- {item}")
    return "\n".join(lines) + "\n"


def build_summary_payload(
    results: list[ModelBakeoffResult],
    *,
    baseline_model: str,
    winners: dict[str, tuple[bool, list[str]]],
    repeat: int,
    seed: int,
) -> dict[str, Any]:
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "baseline_model": baseline_model,
        "repeat": repeat,
        "seed": seed,
        "tool_accuracy_margin": TOOL_ACCURACY_MARGIN,
        "clearly_beats_rule": (
            "pass_rate >= baseline on default, poisoned_history, and tool_call_accuracy; "
            "outcome_consistency_rate >= baseline on each suite; "
            f"tool_call_accuracy >= baseline + margin and per-case >={TOOL_SUITE_PER_CASE_MIN:.0%}"
        ),
        "tool_suite_per_case_min": TOOL_SUITE_PER_CASE_MIN,
        "llama32_assumptions": list(LLAMA32_TOOLCALL_ASSUMPTIONS),
        "models": [
            {
                "model": r.model,
                "tokens_per_sec": r.tokens_per_sec,
                "clearly_beats_baseline": winners.get(r.model, (False, []))[0],
                "clearly_beats_detail": winners.get(r.model, (False, []))[1],
                "suites": {k: asdict(v) for k, v in r.suites.items()},
            }
            for r in results
        ],
    }


async def run_bakeoff(
    models: list[str],
    *,
    repeat: int,
    seed: int,
    output_dir: Path,
    mock: bool,
    baseline_model: str,
) -> int:
    os.environ["HEARTH_EVAL_HERMETIC_ONLY"] = "1"
    output_dir.mkdir(parents=True, exist_ok=True)
    case_json_dir = output_dir / "cases"

    settings_stub = Settings(data_dir=output_dir / "log-placeholder")
    configure_logging(settings_stub.log_level)

    ordered = list(dict.fromkeys(models))
    if baseline_model not in ordered:
        ordered.insert(0, baseline_model)

    results: list[ModelBakeoffResult] = []
    for model in ordered:
        print(f"\n=== model={model!r} ===", flush=True)
        suites: dict[str, SuiteResult] = {}
        for suite in ("default", "poisoned_history", "tool_call_accuracy"):
            print(f"--- suite={suite} repeat={repeat} seed={seed} ---", flush=True)
            t0 = time.perf_counter()
            suites[suite] = await run_suite(
                model=model,
                suite=suite,  # type: ignore[arg-type]
                repeat=repeat,
                seed=seed,
                work_parent=output_dir / "work",
                mock=mock,
                emit_case_json_dir=case_json_dir,
            )
            elapsed = time.perf_counter() - t0
            s = suites[suite]
            print(
                f"{suite}: {s.passed}/{s.total} ({s.pass_rate:.1%}) "
                f"p50={s.p50_latency_s:.2f}s p95={s.p95_latency_s:.2f}s "
                f"rss_peak={s.peak_memory_mb:.0f}MB ollama_ps={s.ollama_ps_peak_mb:.0f}MB "
                f"elapsed={elapsed:.0f}s",
                flush=True,
            )
        results.append(ModelBakeoffResult(model=model, suites=suites, tokens_per_sec=None))

    baseline = next((r for r in results if r.model == baseline_model), None)
    winners: dict[str, tuple[bool, list[str]]] = {}
    if baseline:
        for res in results:
            if res.model == baseline_model:
                winners[res.model] = (False, ["baseline model"])
            else:
                winners[res.model] = model_clearly_beats_baseline(res, baseline)

    md = format_markdown_summary(results, baseline_model=baseline_model, winners=winners)
    summary_path = output_dir / "summary.md"
    summary_path.write_text(md, encoding="utf-8")
    payload = build_summary_payload(
        results,
        baseline_model=baseline_model,
        winners=winners,
        repeat=repeat,
        seed=seed,
    )
    json_path = output_dir / "summary.json"
    json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print("\n" + md)
    print(f"Wrote {summary_path} and {json_path}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run multi-model Hearth bake-off (default + poisoned + tool-call suites)."
    )
    parser.add_argument(
        "--models",
        required=True,
        help="Comma-separated Ollama model tags (e.g. llama3.2,mistral:7b).",
    )
    parser.add_argument(
        "--repeat",
        type=int,
        default=DEFAULT_REPEAT,
        help=f"Per-case repeats (default {DEFAULT_REPEAT}).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        help=f"Eval seed (default {DEFAULT_SEED}).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("bakeoff-results"),
        help="Directory for summary.md, summary.json, and per-case JSON.",
    )
    parser.add_argument(
        "--baseline-model",
        default=DEFAULT_BASELINE_MODEL,
        help=f"Comparison baseline (default {DEFAULT_BASELINE_MODEL}).",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Use TestModel (CI / dry orchestration; no Ollama or network calls).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned runs and exit (no Ollama).",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    if not models:
        print("No models given", file=sys.stderr)
        raise SystemExit(2)

    if args.dry_run:
        print(
            f"Would run bake-off: models={models} repeat={args.repeat} seed={args.seed} "
            f"baseline={args.baseline_model} output={args.output_dir}"
        )
        print("Suites: evals/default.yaml, evals/poisoned-history.yaml, evals/tool-call-accuracy.yaml")
        print("HERMETIC: skips cases with requires_live_web")
        raise SystemExit(0)

    if args.repeat < 1:
        print("--repeat must be >= 1", file=sys.stderr)
        raise SystemExit(2)

    rc = asyncio.run(
        run_bakeoff(
            models,
            repeat=args.repeat,
            seed=args.seed,
            output_dir=args.output_dir.resolve(),
            mock=args.mock,
            baseline_model=args.baseline_model,
        )
    )
    raise SystemExit(rc)


if __name__ == "__main__":
    main()