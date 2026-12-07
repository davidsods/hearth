"""Nb eval file-search env (no hearth_daemon import — hearth-nb pytest venv)."""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol


class _EvalWorkDir(Protocol):
    config: Any


def _eval_work_dir(runtime: _EvalWorkDir) -> Path | None:
    cfg = getattr(runtime, "config", None)
    work_dir = getattr(cfg, "work_dir", None) if cfg is not None else None
    if work_dir is not None:
        return Path(work_dir)
    db_path = getattr(runtime, "db_path", None)
    if db_path is not None:
        return Path(db_path).parent
    return None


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
    work_dir = _eval_work_dir(runtime)
    fixture_root = (
        str(eval_file_search_fixture_root(work_dir)) if work_dir is not None else None
    )
    os.environ[flag_key] = "1"
    if fixture_root and not (prev_roots or "").strip():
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