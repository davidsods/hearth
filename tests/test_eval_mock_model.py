"""Mock-model eval run (CI smoke — no Ollama)."""

from __future__ import annotations

import pytest
from pydantic_evals import Case, Dataset

from hearth_daemon.eval.evaluators import HearthBehaviorCheck, NoToolSyntaxInReply
from hearth_daemon.eval.loader import load_dataset
from hearth_daemon.eval.models import HearthEvalOutput, output_to_dict
from hearth_daemon.eval.runner import EvalRunConfig, _case_passed, evaluate_dataset
from hearth_daemon.config import Settings
from pydantic_ai.models.test import TestModel


@pytest.mark.asyncio
async def test_mock_model_smoke(tmp_path) -> None:
    tiny = Dataset(
        name="ci-smoke",
        cases=[
            Case(
                name="mock-greet",
                inputs={"prompt": "Hello!"},
                evaluators=[HearthBehaviorCheck(rule="greeting_short")],
            )
        ],
        evaluators=[NoToolSyntaxInReply()],
    )
    settings = Settings(data_dir=tmp_path / "cfg")
    config = EvalRunConfig(
        settings=settings,
        work_dir=tmp_path / "work",
        test_model=TestModel(custom_output_text="Hi there!", call_tools=[]),
    )

    _, rows, passed, total, _metrics = await evaluate_dataset(tiny, config, progress=False)
    assert total == 1
    assert passed == 1
    assert rows[0].pass_count == 1


@pytest.mark.asyncio
async def test_exact_reply_evaluators_accept_canned_output() -> None:
    ds = load_dataset()
    case = next(c for c in ds.cases if c.name == "exact-reply")
    dataset = Dataset(
        name="canned",
        cases=[case],
        evaluators=[NoToolSyntaxInReply()],
    )

    async def task(_raw):
        return output_to_dict(
            HearthEvalOutput(reply="hearth-eval-ok", tools_invoked=[])
        )

    report = await dataset.evaluate(task, progress=False, max_concurrency=1)
    assert _case_passed(report.cases[0])