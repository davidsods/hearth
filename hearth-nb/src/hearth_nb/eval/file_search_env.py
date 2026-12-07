"""Nb eval file-search env (no hearth_daemon import — hearth-nb pytest venv)."""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol


class _EvalWorkDir(Protocol):
    config: Any


def eval_file_search_fixture_root(work_dir: Path) -> Path:
    root = work_dir / "local-search-fixtures"
    root.mkdir(parents=True, exist_ok=True)
    readme = root / "README-eval-fixture.md"
    if not readme.is_file():
        readme.write_text(
            "# eval fixture README\nLocal file search nb eval roots.\n",
            encoding="utf-8",
        )
    return root


@contextmanager
def enable_eval_file_search(runtime: _EvalWorkDir):
    """Turn on nb file search for shared eval turns and scope roots to the work dir."""
    flag_key = "HEARTH_NB_FILE_SEARCH_ENABLED"
    roots_key = "HEARTH_FILE_SEARCH_ROOTS"
    prev_flag = os.environ.get(flag_key)
    prev_roots = os.environ.get(roots_key)
    fixture_root = str(eval_file_search_fixture_root(Path(runtime.config.work_dir)))
    os.environ[flag_key] = "1"
    if not (prev_roots or "").strip():
        os.environ[roots_key] = fixture_root
    try:
        yield
    finally:
        if prev_flag is None:
            os.environ.pop(flag_key, None)
        else:
            os.environ[flag_key] = prev_flag
        if prev_roots is None:
            os.environ.pop(roots_key, None)
        else:
            os.environ[roots_key] = prev_roots