"""Old-engine graded output stays byte-stable across the nb eval adapter.

``--engine old`` never enters ``hearth_nb.eval.agent_entry``. These bytes are
the harness result with ``trace_id`` removed: that id is a fresh debug field
and is not graded. Two runs of the same hermetic case must match each other
and this frozen payload.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic_ai.models.test import TestModel

from hearth_daemon.config import Settings
from hearth_daemon.eval.models import HearthEvalInputs, HearthEvalOutput, output_to_dict
from hearth_daemon.eval.runner import EvalRunConfig, EvalRuntime, _run_case_inputs

_WEB = (
    '{"pattern_preference_saved": false, "pending_approval": false, '
    '"preference_key": null, "preference_value": null, '
    '"reply": "Jane Austen wrote Pride and Prejudice.\\n\\n'
    'Sources:\\n- hearth-eval-search.example (https://hearth-eval-search.example/pride)", '
    '"timed_out": false, "tools_invoked": ["search_web", "research_web_page"]}'
)
_PREFERENCE = (
    '{"pattern_preference_saved": true, "pending_approval": false, '
    '"preference_key": "favorite_color", "preference_value": "green", '
    '"reply": "Saved your preference: favorite color is green.", '
    '"timed_out": false, "tools_invoked": ["save_preference", "list_preferences"]}'
)


def _graded(out: HearthEvalOutput) -> str:
    data = output_to_dict(out)
    data.pop("trace_id", None)
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


async def _run(tmp_path: Path, name: str, model: TestModel, parsed: HearthEvalInputs) -> str:
    settings = Settings(data_dir=tmp_path / name, web_research_enabled=True)
    cfg_kwargs: dict = {
        "settings": settings,
        "work_dir": tmp_path / f"{name}-work",
        "mode": "full_agent",
        "test_model": model,
    }
    if name != "default-engine":
        cfg_kwargs["engine"] = "old"
    runtime = EvalRuntime(EvalRunConfig(**cfg_kwargs))
    try:
        out = await _run_case_inputs(runtime, parsed, name)
    finally:
        runtime.close()
    assert len(out.trace_id) == 32
    return _graded(out)


@pytest.mark.asyncio
async def test_old_engine_web_result_is_byte_identical(tmp_path: Path) -> None:
    model = TestModel(
        call_tools=["search_web", "research_web_page"],
        custom_output_text="model-said-this",
        seed=42,
    )
    parsed = HearthEvalInputs(
        prompt="Use the web to find who wrote Pride and Prejudice.",
        hermetic_search_urls=["https://hearth-eval-search.example/pride"],
        web_fixture_url="hearth-eval-search.example",
        web_fixture_html=(
            "Pride and Prejudice is a novel by Jane Austen, published in 1813.\n"
        ),
    )
    first = await _run(tmp_path / "a", "web", model, parsed)
    second = await _run(tmp_path / "b", "web", model, parsed)
    assert first == second == _WEB


@pytest.mark.asyncio
async def test_old_engine_preference_result_is_byte_identical(tmp_path: Path) -> None:
    model = TestModel(custom_output_text="model-said-this", seed=42)
    parsed = HearthEvalInputs(prompt="Remember that my favorite color is green")
    first = await _run(tmp_path / "a", "pref", model, parsed)
    second = await _run(tmp_path / "b", "pref", model, parsed)
    assert first == second == _PREFERENCE


@pytest.mark.asyncio
async def test_default_engine_graded_output_matches_explicit_old(tmp_path: Path) -> None:
    """Default ``EvalRunConfig.engine`` is ``old``; graded bytes match ``--engine old``."""
    model = TestModel(custom_output_text="model-said-this", seed=42)
    parsed = HearthEvalInputs(prompt="Remember that my favorite color is green")
    explicit_old = await _run(tmp_path / "explicit", "pref", model, parsed)
    default_engine = await _run(tmp_path / "default", "default-engine", model, parsed)
    assert default_engine == explicit_old
