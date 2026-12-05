"""hearth-nb egress audit (HEA-129 re-export) and summarize policy (HEA-158)."""

from __future__ import annotations

import sys

from hearth_daemon.egress import (  # noqa: F401
    maybe_install_egress_logger,
    stop_egress_sampler,
)
from hearth_nb.egress_policy import summarize

__all__ = [
    "main",
    "maybe_install_egress_logger",
    "stop_egress_sampler",
    "summarize",
]


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) >= 2 and args[0] == "summarize":
        raise SystemExit(summarize(args[1]))
    print("usage: python -m hearth_nb.egress summarize <log-path>", file=sys.stderr)
    raise SystemExit(2)


if __name__ == "__main__":
    main()