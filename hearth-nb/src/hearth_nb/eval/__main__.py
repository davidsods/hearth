"""Delegate to hearth_daemon.eval with engine=nb (shared harness, HEA-158)."""

from __future__ import annotations

import sys


def _ensure_engine_nb(argv: list[str]) -> list[str]:
    for i, arg in enumerate(argv):
        if arg == "--engine":
            if i + 1 < len(argv):
                argv[i + 1] = "nb"
            return argv
        if arg.startswith("--engine="):
            return [*argv[:i], "--engine=nb", *argv[i + 1 :]]
    return ["--engine", "nb", *argv]


def main() -> None:
    from hearth_nb.egress import maybe_install_egress_logger

    maybe_install_egress_logger()
    from hearth_daemon.eval.__main__ import main as daemon_eval_main

    raw = list(sys.argv[1:])
    daemon_eval_main(_ensure_engine_nb(raw))


if __name__ == "__main__":
    main()
