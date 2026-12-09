"""Local diagnostics bundle helpers for hearth-nb (no secrets, nothing uploaded)."""

from __future__ import annotations

import json
import platform
import time
import zipfile
from pathlib import Path
from typing import Any

from hearth_nb import __version__
from hearth_nb.app import load_settings
from hearth_nb.store.backup import backup_status


def backup_summary_payload(data_dir: Path) -> dict[str, Any]:
    return backup_status(data_dir, include_backups_dir=False)


def build_diagnostics_bundle(*, out_dir: Path | None = None) -> Path:
    settings = load_settings()
    data_dir = Path(settings.data_dir)
    target = Path(out_dir or data_dir / "diagnostics")
    target.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = target / f"hearth-nb-diagnostics-{stamp}.zip"
    meta = {
        "version": __version__,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "backup": backup_summary_payload(data_dir),
    }
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("meta.json", json.dumps(meta, indent=2, sort_keys=True) + "\n")
    return out