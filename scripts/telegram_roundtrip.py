#!/usr/bin/env python3
"""CLI entry for the HEA-94 Telegram round-trip harness.

Exit codes: 0 pass, 1 graded failure, 2 usage, 3 no user session,
4 transport or missing Whisper prerequisites.
A JSON report path is printed as ``REPORT: <path>``. See docs/telegram-roundtrip.md.
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
_NB_SRC = _ROOT / "hearth-nb" / "src"
_DEV_SRC = _ROOT / "hearth-nb-dev" / "src"
for extra in (_SRC, _NB_SRC, _DEV_SRC):
    if extra.is_dir() and str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from hearth_nb_dev.telegram_roundtrip import main
from hearth_nb_dev.test_quality.roundtrip_suite_setup import (
    maybe_apply_suite_setup_for_run,
    strip_suite_setup_argv,
)


if __name__ == "__main__":
    cli_argv = sys.argv[1:]
    maybe_apply_suite_setup_for_run(cli_argv)
    sys.argv[1:] = strip_suite_setup_argv(cli_argv)
    raise SystemExit(main())
