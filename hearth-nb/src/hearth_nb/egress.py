"""Re-export the shared hearth_daemon egress audit hook (HEA-129; stdlib only).

The nb hash-pinned venv does not install hearth-daemon; Mac nb-test and eval
set PYTHONPATH to the repo ``src/`` tree (see ``com.hearth.nb-test`` plist).
No duplicate logger — one implementation in ``hearth_daemon.egress``.
"""

from __future__ import annotations

from hearth_daemon.egress import (  # noqa: F401
    main,
    maybe_install_egress_logger,
    stop_egress_sampler,
    summarize,
)

__all__ = [
    "main",
    "maybe_install_egress_logger",
    "stop_egress_sampler",
    "summarize",
]


if __name__ == "__main__":
    main()