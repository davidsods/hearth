"""CLI: local Ollama eval via pydantic-evals (`python -m hearth_daemon.eval`)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import tempfile
from pathlib import Path

from pydantic_ai.models.test import TestModel

from hearth_daemon.config import Settings
from hearth_daemon.eval.loader import load_dataset
from hearth_daemon.eval.runner import EvalRunConfig, EvalSummaryRow, evaluate_dataset
from hearth_daemon.logging_setup import configure_logging
from hearth_daemon.ollama_client import check_ollama


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Hearth assistant eval dataset (throwaway DB; pydantic-evals)."
    )
    parser.add_argument(
        "--with-history-from-fixture",
        action="store_true",
        help="Use evals/poisoned-history.yaml (poisoned thread per case).",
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
        default=1,
        metavar="N",
        help="Run each case N times (Mac verify may use 3 for flaky detection).",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Use pydantic-ai TestModel (CI smoke; no Ollama).",
    )
    parser.add_argument(
        "--check-schema",
        action="store_true",
        help="Load dataset and exit (schema validation only).",
    )
    return parser


def _format_row(row: EvalSummaryRow, *, repeat: int) -> str:
    if repeat > 1:
        status = "PASS" if row.pass_count >= repeat else ("FLAKY" if row.flaky else "FAIL")
        tally = f"{row.pass_count}/{row.run_count}"
    else:
        status = "PASS" if row.pass_count >= 1 else "FAIL"
        tally = "1/1" if row.pass_count else "0/1"
    flaky = " flaky" if row.flaky else ""
    reason = f"\t{row.last_reason}" if row.last_reason else ""
    return f"{status}\t{row.name}\t{tally}{flaky}{reason}"


async def _async_main(args: argparse.Namespace) -> int:
    dataset = load_dataset(
        args.dataset,
        with_poisoned_history=args.with_history_from_fixture,
    )
    if args.check_schema:
        print(f"schema OK: {dataset.name!r} ({len(dataset.cases)} cases)")
        return 0

    eval_work = Path(tempfile.mkdtemp(prefix="hearth-eval-")).resolve()
    settings = Settings(data_dir=eval_work / "settings-placeholder")
    configure_logging(settings.log_level)

    test_model = None
    if args.mock:
        test_model = TestModel(custom_output_text="Hearth mock eval OK.", call_tools=[])
    else:
        await check_ollama(settings)

    run_config = EvalRunConfig(
        settings=settings,
        work_dir=eval_work,
        with_poisoned_history=args.with_history_from_fixture,
        test_model=test_model,
    )
    case_filter = set(args.cases) if args.cases else None
    if case_filter:
        missing = case_filter - {c.name for c in dataset.cases if c.name}
        if missing:
            print(f"No matching cases for {missing!r}", file=sys.stderr)
            return 2

    rows: list[EvalSummaryRow] = []

    def _collect(row: EvalSummaryRow) -> None:
        print(_format_row(row, repeat=args.repeat), flush=True)
        rows.append(row)

    _, _, passed, total = await evaluate_dataset(
        dataset,
        run_config,
        repeat=args.repeat,
        case_filter=case_filter,
        progress=False,
        on_case_done=_collect,
    )

    flaky = sum(1 for r in rows if r.flaky)
    print(
        f"\n{passed}/{total} passed "
        f"(dataset={dataset.name!r}, model={settings.ollama_model!r}, "
        f"fixture={'yes' if args.with_history_from_fixture else 'no'}, "
        f"repeat={args.repeat}, flaky_cases={flaky})"
    )
    if passed < total or flaky:
        return 1
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    raise SystemExit(asyncio.run(_async_main(args)))


if __name__ == "__main__":
    main()