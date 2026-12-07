"""Resolve the notebook SQLite backend from ``HEARTH_DATA_DIR`` / eval overrides."""

from __future__ import annotations

import os
from pathlib import Path

from hearth_nb.document_memory import hearth_db_store, resolve_hearth_db_path
from hearth_nb.notebook.backend import HearthDbNotebookBackend, MemoryNotebookBackend, NotebookBackend
from hearth_nb.notebook.store import init_notebook_schema


def _ensure_schema(conn: object, lock: object) -> None:
    with lock:  # type: ignore[arg-type]
        init_notebook_schema(conn)  # type: ignore[arg-type]


def notebook_backend_for_data_dir(data_dir: Path) -> NotebookBackend:
    store = hearth_db_store(data_dir)
    _ensure_schema(store._conn, store._lock)  # noqa: SLF001
    return HearthDbNotebookBackend(store)


def notebook_backend_for_eval_db(db_path: Path) -> NotebookBackend:
    """When ``HEARTH_HEARTH_DB`` points at the harness throwaway DB."""
    from hearth_nb.document_memory import HearthDbStore

    path = Path(db_path).expanduser()
    store = HearthDbStore(path)
    _ensure_schema(store._conn, store._lock)  # noqa: SLF001
    return HearthDbNotebookBackend(store)


def notebook_backend_from_env(data_dir: Path) -> NotebookBackend:
    override = os.environ.get("HEARTH_HEARTH_DB", "").strip()
    if override:
        return notebook_backend_for_eval_db(Path(override))
    _ = resolve_hearth_db_path(data_dir)
    return notebook_backend_for_data_dir(data_dir)


def memory_notebook_backend(memory: object) -> NotebookBackend:
    _ensure_schema(memory._conn, memory._lock)  # noqa: SLF001  # type: ignore[attr-defined]
    return MemoryNotebookBackend(memory)