"""Tool-call accuracy dataset loads and has >= 20 cases."""

from __future__ import annotations

from hearth_daemon.eval.loader import TOOL_CALL_DATASET, load_dataset


def test_tool_call_dataset_loads() -> None:
    ds = load_dataset(TOOL_CALL_DATASET)
    assert ds.name == "hearth-tool-call-accuracy"
    assert len(ds.cases) >= 20