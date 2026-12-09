"""Multi-model bake-off on the hearth-nb eval engine (HEA-46)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from hearth_daemon.config import Settings
from hearth_daemon.eval.bakeoff import (
    DEFAULT_BASELINE_MODEL,
    DEFAULT_REPEAT,
    DEFAULT_SEED,
    ModelBakeoffResult,
    SuiteResult,
    TOOL_CALL_DATASET,
    _dataset_for_suite,
    _row_to_case_json,
    _suite_with_poisoned,
    build_summary_payload,
    format_markdown_summary,
    model_clearly_beats_baseline,
)
from hearth_daemon.eval.fixtures import offline_web
from hearth_daemon.eval.loader import load_dataset
from hearth_daemon.eval.metrics import _percentile
from hearth_daemon.eval.ollama_metrics import max_ollama_ps_mb, ollama_ps_snapshot
from hearth_daemon.eval.reliability import summarize_suite_consistency
from hearth_daemon.eval.runner import EvalRunConfig, evaluate_dataset
from hearth_daemon.logging_setup import configure_logging
from hearth_daemon.ollama_client import check_ollama
from hearth_nb.model_bakeoff_catalog import filter_bakeoff_model_tags
from pydantic_ai.models.test import TestModel

SuiteName = Literal["default", "poisoned_history", "tool_call_accuracy"]


def _install_nb_eval_hooks() -> None:
    os.environ.setdefault("HEARTH_EGRESS_EVAL_MODE", "1")
    from hearth_nb_dev.eval.__main__ import install_nb_eval_runtime

    install_nb_eval_runtime()


def _enable_suite_env(suite: SuiteName) -> None:
    if suite == "tool_call_accuracy":
        os.environ.setdefault("HEARTH_NB_EVERYDAY_ENABLED", "1")
    if suite == "default" or suite == "poisoned_history":
        os.environ.setdefault("HEARTH_NB_HISTORY_ENABLED", "1")
        os.environ.setdefault("HEARTH_NB_THREAD_HISTORY_ENABLED", "1")


@contextlib.contextmanager
def _nb_bakeoff_mock_context(*, mock: bool):
    if not mock:
        yield
        return
    from hearth_nb_dev.eval.nb_mock_replay import reset_nb_recorded_reply_case, set_nb_recorded_reply_case

    token = set_nb_recorded_reply_case(True)
    try:
        yield
    finally:
        reset_nb_recorded_reply_case(token)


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

    _enable_suite_env(suite)

    settings = Settings(
        data_dir=work / "settings-placeholder",
        ollama_model=model,
    )
    test_model = None
    if mock:
        settings = settings.model_copy(update={"intent_router_mode": "deterministic"})
        test_model = TestModel(
            custom_output_text="Hearth nb bakeoff mock reply.",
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
        engine="nb",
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
    _install_nb_eval_hooks()
    output_dir.mkdir(parents=True, exist_ok=True)
    case_json_dir = output_dir / "cases"

    settings_stub = Settings(data_dir=output_dir / "log-placeholder")
    configure_logging(settings_stub.log_level)

    ordered = list(dict.fromkeys(models))
    if baseline_model not in ordered:
        ordered.insert(0, baseline_model)

    results: list[ModelBakeoffResult] = []
    with _nb_bakeoff_mock_context(mock=mock):
        for model in ordered:
            print(f"\n=== model={model!r} engine=nb ===", flush=True)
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
    payload["engine"] = "nb"
    json_path = output_dir / "summary.json"
    json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print("\n" + md)
    print(f"Wrote {summary_path} and {json_path}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run multi-model Hearth bake-off on the hearth-nb eval engine."
    )
    parser.add_argument(
        "--models",
        required=True,
        help="Comma-separated Ollama model tags (e.g. llama3.2,gpt-oss:20b).",
    )
    parser.add_argument("--repeat", type=int, default=DEFAULT_REPEAT)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--output-dir", type=Path, default=Path("bakeoff-results"))
    parser.add_argument("--baseline-model", default=DEFAULT_BASELINE_MODEL)
    parser.add_argument("--mock", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    if not models:
        print("No models given", file=sys.stderr)
        raise SystemExit(2)

    if args.dry_run:
        allowed, rejected = filter_bakeoff_model_tags(models)
        print(
            f"Would run nb bake-off: models={allowed} rejected={rejected} "
            f"repeat={args.repeat} seed={args.seed} baseline={args.baseline_model}"
        )
        print("Suites: evals/default.yaml, evals/poisoned-history.yaml, evals/tool-call-accuracy.yaml")
        raise SystemExit(0 if not rejected else 2)

    allowed, rejected = filter_bakeoff_model_tags(models)
    if rejected:
        for line in rejected:
            print(f"rejected model: {line}", file=sys.stderr)
        raise SystemExit(2)
    if not allowed:
        print("No allowed models after catalog filter", file=sys.stderr)
        raise SystemExit(2)

    if args.repeat < 1:
        print("--repeat must be >= 1", file=sys.stderr)
        raise SystemExit(2)

    rc = asyncio.run(
        run_bakeoff(
            allowed,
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