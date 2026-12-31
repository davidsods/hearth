"""Run the synthetic HEA-769 export journey without the model or chat runner."""

import asyncio
from pathlib import Path

import yaml

from hearth_nb_dev.eval.data_export_fixture import use_data_export_eval_fixture


def test_chosen_folder_export_is_private_and_preserves_previous_export(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    dataset = Path(__file__).resolve().parents[2] / "evals/features/hea769-mac-export-data.yaml"
    [case] = yaml.safe_load(dataset.read_text(encoding="utf-8"))["cases"]
    with use_data_export_eval_fixture(case["metadata"]) as replay:
        asyncio.run(replay(None, None, "769"))
