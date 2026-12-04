#!/usr/bin/env python3
"""CLI entry for the HEA-94 Telegram round-trip harness.

Exit codes: 0 pass, 1 graded failure, 2 usage, 3 no user session, 4 transport.
A JSON report path is printed as ``REPORT: <path>``. See docs/telegram-roundtrip.md.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from hearth_daemon.telegram_roundtrip import main

if __name__ == "__main__":
    raise SystemExit(main())
