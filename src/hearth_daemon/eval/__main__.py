"""CLI: local Ollama eval (`python -m hearth_daemon.eval`)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import tempfile
from pathlib import Path

from hearth_daemon.config import Settings
from hearth_daemon.eval.cases import DEFAULT_EVAL_CASES
from hearth_daemon.eval.runner import run_eval_suite
from hearth_daemon.logging_setup import configure_logging
from hearth_daemon.ollama_client import check_ollama


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Hearth agent eval prompts against local Ollama (throwaway DB)."
    )
    parser.add_argument(
        "--with-history-from-fixture",
        action="store_true",
        help="Preload poisoned thread fixture before each case (E2E regression).",
    )
    parser.add_argument(
        "--case",
        action="append",
        dest="cases",
        metavar="NAME",
        help="Run only named case(s) from the default suite.",
    )
    return parser


async def _async_main(args: argparse.Namespace) -> int:
    eval_work = Path(tempfile.mkdtemp(prefix="hearth-eval-")).resolve()
    settings = Settings(data_dir=eval_work / "settings-placeholder")
    configure_logging(settings.log_level)
    await check_ollama(settings)

    cases = list(DEFAULT_EVAL_CASES)
    if args.cases:
        wanted = set(args.cases)
        cases = [c for c in cases if c.name in wanted]
        if not cases:
            print(f"No matching cases for {wanted!r}", file=sys.stderr)
            return 2

    failed = 0

    def _print_row(row) -> None:
        nonlocal failed
        status = "PASS" if row.ok else "FAIL"
        tools = ",".join(row.tools_invoked) if row.tools_invoked else "-"
        print(
            f"{status}\t{row.case.name}\t{row.latency_s:.2f}s\t{row.reason}\t"
            f"tools={tools}\n  reply: {row.reply[:500]!r}",
            flush=True,
        )
        if not row.ok:
            failed += 1

    results = await run_eval_suite(
        settings,
        cases=cases,
        with_poisoned_history=args.with_history_from_fixture,
        temp_dir=eval_work,
        on_case_done=_print_row,
    )

    print(
        f"\n{len(results) - failed}/{len(results)} passed "
        f"(model={settings.ollama_model!r}, "
        f"fixture={'yes' if args.with_history_from_fixture else 'no'})"
    )
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    raise SystemExit(asyncio.run(_async_main(args)))


if __name__ == "__main__":
    main()