#!/usr/bin/env python3
"""CLI entry for the HEA-94 Telegram round-trip harness.

Exit codes: 0 pass, 1 graded failure, 2 usage, 3 no user session, 4 transport.
A JSON report path is printed as ``REPORT: <path>``. See docs/telegram-roundtrip.md.
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
_NB_SRC = _ROOT / "hearth-nb" / "src"
for extra in (_SRC, _NB_SRC):
    if extra.is_dir() and str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from hearth_daemon.telegram_roundtrip import main
from hearth_nb.test_quality.roundtrip_suite_setup import maybe_apply_suite_setup_for_run


if __name__ == "__main__":
    maybe_apply_suite_setup_for_run(sys.argv[1:])
    raise SystemExit(main())