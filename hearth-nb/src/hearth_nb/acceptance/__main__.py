"""CLI: python -m hearth_nb.acceptance [--real-model MODEL] [--repeat N]."""

from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
from pathlib import Path


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m hearth_nb.acceptance")
    parser.add_argument("--real-model", metavar="MODEL", help="Local Ollama model, for example llama3.2")
    parser.add_argument("--repeat", type=int, default=1, help="Fresh runs per scenario. Flag-on on the Mac uses 5.")
    parser.add_argument("--scenario", action="append", default=None)
    parser.add_argument("--registry", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.repeat < 1:
        raise SystemExit("--repeat must be >= 1")
    from hearth_nb.acceptance.suite import run_registry

    work = Path(tempfile.mkdtemp(prefix="hearth-acceptance-"))
    report = asyncio.run(
        run_registry(
            work,
            real_model=args.real_model,
            repeat=args.repeat,
            only=set(args.scenario) if args.scenario else None,
            registry=args.registry,
        )
    )
    print(report.text)
    raise SystemExit(0 if report.ok else 1)


if __name__ == "__main__":
    main(sys.argv[1:])
