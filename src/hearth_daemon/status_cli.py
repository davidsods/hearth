"""CLI entry for ``hearth-daemon --status``."""

from __future__ import annotations

import asyncio
import json
import sys

from hearth_daemon.config import Settings
from hearth_daemon.runtime_status import build_menu_status, write_runtime_status


def run_status(settings: Settings | None = None, *, json_output: bool = True) -> int:
    settings = settings or Settings()
    doc = asyncio.run(build_menu_status(settings))
    write_runtime_status(settings.data_dir, doc)
    if json_output:
        json.dump(doc.to_dict(), sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(f"{doc.state.value}: {doc.summary}\n")
    return 0 if doc.state.value in ("working", "starting") else 1