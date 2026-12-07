"""Delegate to hearth_daemon.eval with engine=nb (shared harness, HEA-158)."""

from __future__ import annotations

import os
import sys
import tempfile


def _ensure_engine_nb(argv: list[str]) -> list[str]:
    for i, arg in enumerate(argv):
        if arg == "--engine":
            if i + 1 < len(argv):
                argv[i + 1] = "nb"
            return argv
        if arg.startswith("--engine="):
            return [*argv[:i], "--engine=nb", *argv[i + 1 :]]
    return ["--engine", "nb", *argv]


def _maybe_enable_everyday_eval(argv: list[str]) -> None:
    for i, arg in enumerate(argv):
        if arg == "--dataset" and i + 1 < len(argv):
            if "reliability-everyday" in argv[i + 1]:
                os.environ.setdefault("HEARTH_NB_EVERYDAY_ENABLED", "1")
            return
        if arg.startswith("--dataset=") and "reliability-everyday" in arg:
            os.environ.setdefault("HEARTH_NB_EVERYDAY_ENABLED", "1")
            return


def _ensure_nb_eval_egress() -> None:
    os.environ["HEARTH_EGRESS_EVAL_MODE"] = "1"
    if os.environ.get("HEARTH_EGRESS_LOG", "").strip():
        return
    fd, log_name = tempfile.mkstemp(prefix="hearth-nb-eval-egress-", suffix=".jsonl")
    os.close(fd)
    os.environ["HEARTH_EGRESS_LOG"] = log_name


def main() -> None:
    from hearth_nb.egress import maybe_install_egress_logger

    _ensure_nb_eval_egress()
    maybe_install_egress_logger()
    raw = list(sys.argv[1:])
    _maybe_enable_everyday_eval(raw)
    if raw and raw[0] == "capture":
        from hearth_nb.eval.capture import run_capture

        raise SystemExit(run_capture(raw[1:]))
    from hearth_daemon.eval.__main__ import main as daemon_eval_main

    daemon_eval_main(_ensure_engine_nb(raw))


if __name__ == "__main__":
    main()