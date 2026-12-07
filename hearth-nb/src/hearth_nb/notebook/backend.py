"""SQLite backend protocol for notebook store (``_lock`` + ``_conn``)."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class NotebookBackend(Protocol):
    _lock: Any
    _conn: Any


class HearthDbNotebookBackend:
    """Adapter around :class:`~hearth_nb.document_memory.HearthDbStore`."""

    def __init__(self, hearth_db: object) -> None:
        self._lock = hearth_db._lock  # noqa: SLF001
        self._conn = hearth_db._conn  # noqa: SLF001


class MemoryNotebookBackend:
    """Adapter around eval ``MemoryStore`` (same ``hearth.db`` path under nb eval)."""

    def __init__(self, memory: object) -> None:
        self._lock = memory._lock  # noqa: SLF001
        self._conn = memory._conn  # noqa: SLF001