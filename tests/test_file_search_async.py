"""Async file search bounds."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from hearth_daemon.tools.file_search import set_file_search_backend_for_tests, search_files_async


@pytest.mark.asyncio
async def test_search_files_async_times_out_slow_backend(tmp_path: Path) -> None:
    slow = tmp_path / "slow-root"
    slow.mkdir()

    def _stall(_roots: list[Path], _term: str, _limit: int) -> list:
        time.sleep(2.0)
        return []

    set_file_search_backend_for_tests(_stall)
    started = time.perf_counter()
    hits = await search_files_async("target", roots=[slow], limit=5, timeout_sec=0.05)
    elapsed = time.perf_counter() - started
    assert hits == []
    assert elapsed < 0.5