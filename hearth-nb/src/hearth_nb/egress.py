"""hearth-nb egress audit (HEA-163) and summarize policy (HEA-158)."""

from __future__ import annotations

import sys

from hearth_nb.egress_enforce import EgressRefusedError
from hearth_nb.egress_enforce import maybe_install_egress_enforce
from hearth_nb.egress_logger import maybe_install_egress_logger, stop_egress_sampler
from hearth_nb.egress_policy import summarize

__all__ = [
    "EgressRefusedError",
    "main",
    "maybe_install_egress_enforce",
    "maybe_install_egress_logger",
    "stop_egress_sampler",
    "summarize",
]


def maybe_install_egress_hooks() -> None:
    """Audit logger (when ``HEARTH_EGRESS_LOG`` is set) and optional live enforce guard."""
    maybe_install_egress_logger()
    maybe_install_egress_enforce()


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) >= 2 and args[0] == "summarize":
        raise SystemExit(summarize(args[1]))
    print("usage: python -m hearth_nb.egress summarize <log-path>", file=sys.stderr)
    raise SystemExit(2)


if __name__ == "__main__":
    main()