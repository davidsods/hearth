"""Open the scheduled-job store and report whether the runner exists (HEA-336)."""

from __future__ import annotations

import os
from pathlib import Path

from hearth_nb.scheduled_tasks.store import SQLiteScheduledJobStore
from hearth_nb.store.db import resolve_hearth_db_path


def open_store(data_dir: Path | None = None) -> SQLiteScheduledJobStore:
    base = data_dir if data_dir is not None else Path(os.environ["HEARTH_DATA_DIR"]).expanduser()
    return SQLiteScheduledJobStore(resolve_hearth_db_path(base))
