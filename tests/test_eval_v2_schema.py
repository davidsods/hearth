"""Load evals/v2.yaml (MCP tool-selection cases)."""

from hearth_daemon.eval.loader import V2_DATASET
from pydantic_evals import Dataset

from hearth_daemon.eval.evaluators import CUSTOM_EVALUATOR_TYPES


def test_v2_dataset_schema() -> None:
    ds = Dataset.from_file(V2_DATASET, custom_evaluator_types=CUSTOM_EVALUATOR_TYPES)
    assert ds.name == "hearth-v2"
    names = {c.name for c in ds.cases}
    assert "mcp-echo-select" in names
    assert len(ds.cases) >= 60