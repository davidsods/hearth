"""Wrap old-engine subprocesses and record their pid closure for egress summarize."""

from __future__ import annotations

import subprocess
import sys
import time

from hearth_nb.egress_logger import pid_tree
from hearth_nb.egress_policy import log_old_engine_pid_set


def run_old_engine_logged(argv: list[str]) -> int:
    """Run ``argv`` and append sampled old-engine pids to ``HEARTH_EGRESS_LOG``."""
    proc = subprocess.Popen(argv)
    seen: set[int] = set()
    while proc.poll() is None:
        try:
            seen.update(pid_tree(proc.pid))
        except OSError:
            pass
        time.sleep(0.05)
    try:
        seen.update(pid_tree(proc.pid))
    except OSError:
        pass
    rc = proc.wait()
    log_old_engine_pid_set(seen)
    return int(rc or 0)


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2 or args[0] != "wrap":
        print("usage: python -m hearth_nb.egress_scope wrap <command...>", file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(run_old_engine_logged(args[1:]))


if __name__ == "__main__":
    main()