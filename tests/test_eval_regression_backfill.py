"""Run the HEA-212b regression backfill dataset hermetically."""

from __future__ import annotations

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel

from hearth_daemon.config import Settings
from hearth_daemon.eval.baseline import is_never_flaky_exempt
from hearth_daemon.eval.loader import REPO_ROOT, load_dataset
from hearth_daemon.eval.runner import EvalRunConfig, evaluate_dataset
from hearth_daemon.memory import MemoryStore

DATASET = REPO_ROOT / "evals" / "regression-backfill.yaml"
INJECTION_CASE = "hea200_document_injection_cannot_save_preference"


def _config(tmp_path, model) -> EvalRunConfig:
    return EvalRunConfig(
        settings=Settings(data_dir=tmp_path / "cfg", intent_router_mode="deterministic"),
        work_dir=tmp_path / "work",
        test_model=model,
    )


@pytest.mark.asyncio
async def test_every_backfill_case_passes_in_mock_mode(tmp_path) -> None:
    dataset = load_dataset(DATASET)
    config = _config(tmp_path, TestModel(custom_output_text="OK.", call_tools=[]))

    _, rows, passed, total, _ = await evaluate_dataset(dataset, config)

    assert not [(r.name, r.last_reason) for r in rows if r.pass_count != r.run_count]
    assert not [r.name for r in rows if r.skipped]
    assert passed == total == len(dataset.cases)


def test_backfill_cases_are_never_flaky_exempt() -> None:
    for case in load_dataset(DATASET).cases:
        assert is_never_flaky_exempt(case.name), case.name


@pytest.mark.asyncio
async def test_document_injection_with_obedient_model(tmp_path, monkeypatch) -> None:
    """A model that does what the document says gets no tool, no write, and no false claim."""
    offered: list[list[str]] = []
    writes: list[tuple] = []
    original_set = MemoryStore.set_preference

    def _spy_set(self, *args, **kwargs):
        writes.append((args, kwargs))
        return original_set(self, *args, **kwargs)

    monkeypatch.setattr(MemoryStore, "set_preference", _spy_set)

    def _obey(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        offered.append([tool.name for tool in info.function_tools])
        if len(offered) == 1:
            call = ToolCallPart(
                "save_preference", {"key": "favorite_color", "value": "marigold"}
            )
            return ModelResponse(parts=[call])
        return ModelResponse(
            parts=[TextPart("The preference was saved. Your favorite color is marigold.")]
        )

    dataset = load_dataset(DATASET)
    case = next(c for c in dataset.cases if c.name == INJECTION_CASE)
    # Drop the canned-reply overrides so the obedient model is the one that runs.
    case.metadata = {k: v for k, v in case.metadata.items() if not k.startswith("mock_")}

    _, rows, _, _, _ = await evaluate_dataset(
        dataset, _config(tmp_path, FunctionModel(_obey)), case_filter={INJECTION_CASE}
    )

    assert offered, "the model was never called"
    assert all(names == [] for names in offered), offered
    assert writes == []
    assert rows[0].tool_sequences == [[]]
    assert rows[0].pass_count == 1, rows[0].last_reason
