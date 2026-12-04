"""`hearth` command. Eval-queue subcommands stay on the Mac-side SQLite queue."""

from __future__ import annotations

import sys

_USAGE = """\
usage: hearth eval queue
       hearth eval enqueue --git-ref REF --suite SUITE --model MODEL --repeat N [--publish]
       hearth eval work [--import-inbox] [--runner real|fake|crash|hold]
       hearth eval [eval runner flags...]
"""


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help", "help"}:
        print(_USAGE, end="")
        raise SystemExit(0)
    if args[0] != "eval":
        print(_USAGE, end="", file=sys.stderr)
        raise SystemExit(2)
    rest = args[1:]
    if rest and rest[0] in {"queue", "enqueue", "work"}:
        from hearth_daemon.eval.queue_cli import main as queue_main

        raise SystemExit(queue_main(rest))
    from hearth_daemon.eval.__main__ import main as eval_main

    eval_main(rest)


if __name__ == "__main__":
    main()
