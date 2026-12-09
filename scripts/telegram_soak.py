#!/usr/bin/env python3
"""CLI for HEA-181 nb-test Telegram soak runner (Telethon harness)."""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
for extra in (_ROOT / "src", _ROOT / "hearth-nb" / "src", _ROOT / "hearth-nb-dev" / "src"):
    if extra.is_dir() and str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from hearth_nb_dev.telegram_soak import main


if __name__ == "__main__":
    raise SystemExit(main())