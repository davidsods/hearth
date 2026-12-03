"""Hermetic web search/fetch patches in eval runner."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from hearth_daemon.eval.models import HearthEvalInputs
from hearth_daemon.eval.runner import EvalRunConfig, EvalRuntime
from hearth_daemon.config import Settings
import hearth_daemon.tools.web_research as web_research_mod
import hearth_daemon.tools.web_search as web_search_mod


@pytest.mark.asyncio
async def test_eval_runtime_hermetic_search_and_fetch_fail_hosts(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "cfg")
    config = EvalRunConfig(settings=settings, work_dir=tmp_path / "work")
    runtime = EvalRuntime(config)
    try:
        runtime._install_web_fixture(
            {"hearth-eval-search.example": "Jane Austen wrote Pride and Prejudice."},
            fail_hosts={"hearth-eval-dead.example": 404},
        )
        runtime._install_hermetic_search(
            ["https://hearth-eval-search.example/pride"]
        )
        urls = await web_search_mod.search_web_urls("anything")
        assert urls == ["https://hearth-eval-search.example/pride"]
        text = await web_research_mod.fetch_page_text(
            "https://hearth-eval-search.example/pride"
        )
        assert "Jane Austen" in text
        with pytest.raises(httpx.HTTPStatusError):
            await web_research_mod.fetch_page_text(
                "https://hearth-eval-dead.example/nope"
            )
    finally:
        runtime.close()


def test_restore_web_patches_undoes_hermetic_search(tmp_path: Path) -> None:
    import hearth_daemon.tools.web_search as web_search_mod

    settings = Settings(data_dir=tmp_path / "cfg")
    config = EvalRunConfig(settings=settings, work_dir=tmp_path / "work")
    runtime = EvalRuntime(config)
    live = web_search_mod.search_web_urls
    try:
        runtime._install_hermetic_search(["https://hearth-eval-search.example/a"])
        assert web_search_mod.search_web_urls is not live
        runtime._restore_web_patches()
        assert web_search_mod.search_web_urls is live
    finally:
        runtime.close()