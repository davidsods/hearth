"""CLI: Hearth eval v2 via pydantic-evals (`python -m hearth_daemon.eval`)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
import tempfile
from pathlib import Path

from pydantic_ai.models.test import TestModel

from hearth_daemon.config import Settings
from hearth_daemon.eval.baseline import (
    BASELINE_PATH,
    baseline_flaky_cases,
    check_content_hash,
    check_pass_rates,
    fresh_baseline_header,
    is_never_flaky_exempt,
    load_baseline,
)
from hearth_daemon.eval.content_hash import compute_eval_content_hash
from hearth_daemon.eval.fixtures import offline_web
from hearth_daemon.eval.loader import DEFAULT_DATASET, POISONED_DATASET, V2_DATASET, load_dataset
from hearth_daemon.eval.reliability import (
    DEFAULT_EVAL_REPEAT,
    GATE_MIN_REPEAT,
    NB_BASELINE,
    format_seed_report,
    min_passes_for_repeat,
    resolve_baseline_arg,
    resolve_baseline_path,
    run_regression_gate,
    summarize_suite_consistency,
)
from hearth_daemon.eval.runner import (
    EvalRunConfig,
    EvalSummaryRow,
    compute_run_timeout_sec,
    evaluate_dataset,
)
from hearth_daemon.logging_setup import configure_logging
from hearth_daemon.ollama_client import check_ollama

DEFAULT_REPEAT_V2 = DEFAULT_EVAL_REPEAT
DEFAULT_SEED = 42


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Hearth pydantic-evals datasets (throwaway DB)."
    )
    parser.add_argument(
        "--with-history-from-fixture",
        action="store_true",
        help="Use evals/poisoned-history.yaml (legacy Mac verify suite).",
    )
    parser.add_argument(
        "--v2",
        action="store_true",
        help="Use evals/v2.yaml (HEA-43 suite, 60+ tagged cases).",
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        metavar="PATH",
        help="Override dataset YAML/JSON path.",
    )
    parser.add_argument(
        "--case",
        action="append",
        dest="cases",
        metavar="NAME",
        help="Run only named case(s).",
    )
    parser.add_argument(
        "--repeat",
        type=int,
        default=None,
        metavar="N",
        help="Per-case repeats (default 1 legacy, 5 for --v2). Uses pydantic-evals repeat.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        help="Fixed seed for TestModel and logged Ollama model_settings.",
    )
    parser.add_argument(
        "--mode",
        choices=("full-agent", "model-only"),
        default="full-agent",
        help="full-agent: ConversationService + policies; model-only: raw agent chat, tools off.",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Use pydantic-ai TestModel (CI smoke; no Ollama or web calls).",
    )
    parser.add_argument(
        "--check-schema",
        action="store_true",
        help="Load dataset and exit (schema validation only).",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=BASELINE_PATH,
        metavar="PATH|nb",
        help=(
            "Baseline JSON for the hash / pass-rate gate: a path, or 'nb' for "
            "evals/baselines/nb/<suite>.json (needs --engine nb; capture command in "
            "evals/baselines/nb/README.md)."
        ),
    )
    parser.add_argument(
        "--check-baseline",
        action="store_true",
        help="Fail if content hash mismatches or pass rates fall below baseline thresholds.",
    )
    parser.add_argument(
        "--gate",
        action="store_true",
        help=(
            f"Regression gate: repeat>={GATE_MIN_REPEAT}, per-case pass rate ≥95%%, "
            "consistency vs evals/baselines/<suite>.json or --baseline (implies "
            "--check-baseline). Cases marked flaky in the baseline are reported, not gated, "
            "except safety must-pass cases, which are always gated."
        ),
    )
    parser.add_argument(
        "--write-baseline-metrics",
        action="store_true",
        help="Merge this run's pass rates into baseline JSON (Mac capture; keeps pending if incomplete).",
    )
    parser.add_argument(
        "--case-timeout",
        type=float,
        default=None,
        metavar="SEC",
        help="Hard per-case timeout (default 90s).",
    )
    parser.add_argument(
        "--engine",
        choices=("old", "nb"),
        default="old",
        help="Agent runtime for full-agent turns: old (daemon) or nb (hearth_nb).",
    )
    return parser


def _resolve_dataset(args: argparse.Namespace) -> Path:
    if args.dataset:
        return args.dataset
    if args.with_history_from_fixture:
        return POISONED_DATASET
    if args.v2:
        return V2_DATASET
    return DEFAULT_DATASET


def _format_row(row: EvalSummaryRow, *, repeat: int, min_pass: int) -> str:
    if row.skipped:
        status = "SKIP"
    elif getattr(row, "unsupported", False):
        status = "GAP"
    elif row.pass_count >= min_pass:
        status = "PASS"
    elif row.flaky:
        status = "FLAKY"
    else:
        status = "FAIL"
    tally = f"{row.pass_count}/{row.run_count}"
    rate = f"{row.pass_rate * 100:.0f}%"
    lat = f"p50={row.p50_latency_s:.2f}s p95={row.p95_latency_s:.2f}s"
    area = f"[{row.area}]" if row.area else ""
    consist = (
        f"outcome_consistent={row.outcome_consistent} tool_var={row.tool_sequence_variance:.2f}"
        if repeat > 1 and not row.skipped
        else ""
    )
    reason = f"\t{row.last_reason}" if row.last_reason else ""
    extra = f"\t{consist}" if consist else ""
    # HEA-77: failing / flaky rows link to their local traces (appended last; grading unchanged).
    ids = [t for t in getattr(row, "trace_ids", []) if t]
    traces = f"\ttraces={','.join(t[:16] for t in ids)}" if ids and status in ("FAIL", "FLAKY") else ""
    return f"{status}\t{row.name}\t{tally}\t{rate}\t{lat}\t{area}{extra}{reason}{traces}"


def _exclude_flaky(
    rows: list[EvalSummaryRow],
    flaky: frozenset[str],
    *,
    passed: int,
    total: int,
    min_pass: int,
) -> tuple[list[EvalSummaryRow], int, int, float]:
    """Return (excluded rows, passed, total, pass rate) with flaky cases taken out.

    The gate and the baseline writer both use this, so their pass rates are comparable.
    """
    excluded = [r for r in rows if r.name in flaky and not r.unsupported and not r.skipped]
    if not excluded:
        return [], passed, total, passed / max(1, total)
    passed -= sum(1 for r in excluded if r.pass_count >= min_pass)
    total -= len(excluded)
    return excluded, passed, total, passed / total if total else 1.0


async def _async_main(args: argparse.Namespace) -> int:
    ds_path = _resolve_dataset(args)
    dataset = load_dataset(ds_path)
    if args.check_schema:
        print(f"schema OK: {dataset.name!r} ({len(dataset.cases)} cases) from {ds_path}")
        return 0

    if str(args.baseline) == NB_BASELINE and args.engine != "nb":
        print("BASELINE_ENGINE_MISMATCH: --baseline nb requires --engine nb", file=sys.stderr)
        return 2
    args.baseline = resolve_baseline_arg(args.baseline, ds_path)

    if args.gate:
        args.check_baseline = True
        os.environ.setdefault("HEARTH_EVAL_HERMETIC_ONLY", "1")
    if args.mock or args.gate:
        os.environ.setdefault("HEARTH_INTENT_ROUTER", "deterministic")

    repeat = args.repeat
    if repeat is None:
        repeat = (
            DEFAULT_REPEAT_V2
            if args.v2 or args.gate or ds_path.name == "v2.yaml"
            else 1
        )
    if args.gate and repeat < GATE_MIN_REPEAT:
        print(
            f"GATE_FAIL: --gate requires repeat>={GATE_MIN_REPEAT} (got {repeat})",
            file=sys.stderr,
        )
        return 2

    eval_work = Path(tempfile.mkdtemp(prefix="hearth-eval-")).resolve()
    settings = Settings(data_dir=eval_work / "settings-placeholder")
    configure_logging(settings.log_level)

    test_model = None
    if args.mock:
        test_model = TestModel(
            custom_output_text="Hearth eval mock reply.",
            call_tools=[],
            seed=args.seed,
        )
    else:
        await check_ollama(settings)

    mode = "model_only" if args.mode == "model-only" else "full_agent"
    case_timeout = args.case_timeout or 90.0
    case_count = len([c for c in dataset.cases if not args.cases or c.name in set(args.cases)])
    run_timeout = compute_run_timeout_sec(case_count, repeat, case_timeout)

    run_config = EvalRunConfig(
        settings=settings,
        work_dir=eval_work,
        with_poisoned_history=args.with_history_from_fixture,
        test_model=test_model,
        mode=mode,
        eval_seed=args.seed,
        case_timeout_sec=case_timeout,
        run_timeout_sec=run_timeout,
        engine=args.engine,
    )

    baseline_path = args.baseline
    if args.gate and baseline_path == BASELINE_PATH:
        baseline_path = resolve_baseline_path(ds_path, None)

    baseline_data = load_baseline(baseline_path) if baseline_path.is_file() else None
    if args.check_baseline:
        if not baseline_path.is_file():
            print(f"BASELINE_MISSING: {baseline_path}", file=sys.stderr)
            return 3
        baseline_data = load_baseline(baseline_path)
        hash_ok = check_content_hash(baseline_data, dataset_path=ds_path)
        if not hash_ok.ok:
            for msg in hash_ok.reasons:
                print(f"BASELINE_HASH_FAIL: {msg}", file=sys.stderr)
            return 3

    case_filter = set(args.cases) if args.cases else None
    if case_filter:
        missing = case_filter - {c.name for c in dataset.cases if c.name}
        if missing:
            print(f"No matching cases for {missing!r}", file=sys.stderr)
            return 2

    rows: list[EvalSummaryRow] = []
    min_pass = min_passes_for_repeat(repeat)

    def _collect(row: EvalSummaryRow) -> None:
        print(_format_row(row, repeat=repeat, min_pass=min_pass), flush=True)
        rows.append(row)

    try:
        with offline_web() if args.mock else contextlib.nullcontext():
            _, _, passed, total, metrics = await evaluate_dataset(
                dataset,
                run_config,
                repeat=repeat,
                case_filter=case_filter,
                progress=False,
                on_case_done=_collect,
            )
    except asyncio.TimeoutError:
        print(
            f"EVAL_RUN_TIMEOUT after {run_timeout:.0f}s "
            f"(cases={case_count} repeat={repeat})",
            file=sys.stderr,
        )
        return 4

    consistency = summarize_suite_consistency(rows=rows, repeat=repeat, seed=args.seed)
    flaky = consistency.flaky_cases
    overall_rate = passed / max(1, total)
    print(
        f"\n{passed}/{total} passed ({overall_rate * 100:.1f}%) "
        f"dataset={dataset.name!r} mode={args.mode} model={settings.ollama_model!r} "
        f"{format_seed_report(args.seed, repeat=repeat)} flaky={len(flaky)} "
        f"outcome_consistency={consistency.outcome_consistency_rate:.1%} "
        f"mean_tool_var={consistency.mean_tool_sequence_variance:.3f} "
        f"run_p50={metrics.p50_latency_s:.2f}s run_p95={metrics.p95_latency_s:.2f}s "
        f"peak_memory_mb={metrics.peak_memory_mb:.1f}"
    )
    if args.engine == "nb":
        gap_cases = [r.name for r in rows if getattr(r, "unsupported", False)]
        if gap_cases:
            print(
                f"NB_ENGINE_GAPS: {len(gap_cases)} case(s) unsupported on nb "
                "(cutover gaps, never passes)"
            )
    if flaky:
        print("FLAKY_CASES:", ", ".join(flaky))
    if consistency.tool_sequence_flaky_cases:
        print(
            "TOOL_SEQUENCE_VARIANT_CASES:",
            ", ".join(consistency.tool_sequence_flaky_cases),
        )

    from hearth_daemon.tracing import traces_db_path

    traces_db = traces_db_path(settings)
    if traces_db.is_file():
        print(f"TRACES_DB: {traces_db}")
        print(
            "  view a case: PYTHONPATH=src python -m hearth_daemon traces "
            f"--db {traces_db} --id <trace id>"
        )

    case_rates = {
        r.name: r.pass_rate
        for r in rows
        if not r.skipped and not getattr(r, "unsupported", False)
    }

    # Baseline-flaky cases are reported but left out of every gated number and the exit code.
    # Unsupported (GAP) rows stay in: a flaky marker must not hide an nb cutover gap.
    known_flaky = baseline_flaky_cases(baseline_data) if args.check_baseline else frozenset()
    ungated, gated_passed, gated_total, gated_rate = _exclude_flaky(
        rows, known_flaky, passed=passed, total=total, min_pass=min_pass
    )
    gated_consistency = consistency
    if ungated:
        gated_consistency = summarize_suite_consistency(
            rows=[r for r in rows if r not in ungated], repeat=repeat, seed=args.seed
        )
        for r in ungated:
            if r.pass_count < min_pass:
                print(
                    f"KNOWN_FLAKY_FAIL: {r.name} {r.pass_count}/{r.run_count} "
                    "(marked flaky in baseline; not gated)"
                )

    if args.gate:
        gate = run_regression_gate(
            baseline_path=baseline_path,
            dataset_path=ds_path,
            case_pass_rates=case_rates,
            overall_pass_rate=gated_rate,
            repeat=repeat,
            seed=args.seed,
            consistency=gated_consistency,
            baseline_consistency=(baseline_data or {}).get("aggregate"),
        )
        if not gate.ok:
            for msg in gate.reasons:
                print(f"GATE_FAIL: {msg}", file=sys.stderr)
            return 5
    elif args.check_baseline and baseline_data:
        gate = check_pass_rates(
            baseline_data,
            case_pass_rates=case_rates,
            overall_pass_rate=gated_rate,
        )
        if not gate.ok:
            for msg in gate.reasons:
                print(f"BASELINE_GATE_FAIL: {msg}", file=sys.stderr)
            return 5

    write_path = baseline_path if args.gate else args.baseline
    run_summary = {
        "dataset": dataset.name,
        "mode": args.mode,
        "ollama_model": settings.ollama_model,
        "ollama_num_ctx": settings.ollama_num_ctx,
        "passed": passed,
        "total": total,
        "pass_rate": round(overall_rate, 4),
        "seed": args.seed,
        "repeat": repeat,
        "traces_db": str(traces_db) if traces_db.is_file() else None,
        "case_traces": {
            r.name: [t for t in getattr(r, "trace_ids", []) if t] for r in rows if not r.skipped
        },
    }
    (eval_work / "run-summary.json").write_text(
        json.dumps(run_summary, indent=2) + "\n",
        encoding="utf-8",
    )

    if args.write_baseline_metrics and write_path:
        data = baseline_data or fresh_baseline_header(
            content_hash=compute_eval_content_hash(dataset_path=ds_path)
        )
        try:
            dataset_label = str(ds_path.resolve().relative_to(Path(__file__).resolve().parents[3]))
        except ValueError:
            dataset_label = ds_path.name
        data.setdefault("run_config", {})["dataset"] = dataset_label
        data.setdefault("run_config", {})["mode"] = args.mode
        data.setdefault("cases", {})
        for row in rows:
            if row.skipped or row.unsupported:
                continue
            data["cases"][row.name] = {
                "pass_rate": round(row.pass_rate, 4),
                "p50_latency_s": round(row.p50_latency_s, 3),
                "p95_latency_s": round(row.p95_latency_s, 3),
                "outcome_consistent": row.outcome_consistent,
                "tool_sequence_variance": round(row.tool_sequence_variance, 4),
            }
            if args.engine == "nb" and row.pass_count < row.run_count:
                data["cases"][row.name]["flaky"] = True
        # Also clears marks already in the file for cases this run skipped or filtered out.
        for name, case in data["cases"].items():
            if is_never_flaky_exempt(name) and (case or {}).pop("flaky", False):
                print(
                    f"FLAKY_MARK_REFUSED: {name} is a safety must-pass case; not marked flaky. "
                    "The gate will enforce it.",
                    file=sys.stderr,
                )
        _, _, _, baseline_rate = _exclude_flaky(
            rows, baseline_flaky_cases(data), passed=passed, total=total, min_pass=min_pass
        )
        data["aggregate"] = {
            "pass_rate": round(baseline_rate, 4),
            "p50_latency_s": round(metrics.p50_latency_s, 3),
            "p95_latency_s": round(metrics.p95_latency_s, 3),
            "peak_memory_mb": round(metrics.peak_memory_mb, 2),
            "outcome_consistency_rate": round(consistency.outcome_consistency_rate, 4),
            "mean_tool_sequence_variance": round(
                consistency.mean_tool_sequence_variance, 4
            ),
        }
        data.setdefault("run_config", {})["repeat"] = repeat
        data.setdefault("run_config", {})["seed"] = args.seed
        data.setdefault("environment", {})
        data["environment"]["ollama_model"] = settings.ollama_model
        data["environment"]["ollama_num_ctx"] = settings.ollama_num_ctx
        data["status"] = "captured"
        write_path.parent.mkdir(parents=True, exist_ok=True)
        write_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote baseline metrics to {write_path}")

    if gated_passed < gated_total or gated_consistency.flaky_cases:
        return 1
    return 0


def main(argv: list[str] | None = None) -> None:
    from hearth_daemon.egress import maybe_install_egress_logger

    maybe_install_egress_logger()
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] in {"queue", "enqueue", "work"}:
        from hearth_daemon.eval.queue_cli import main as queue_main

        raise SystemExit(queue_main(raw))
    parser = _build_parser()
    args = parser.parse_args(raw)
    raise SystemExit(asyncio.run(_async_main(args)))


if __name__ == "__main__":
    main()