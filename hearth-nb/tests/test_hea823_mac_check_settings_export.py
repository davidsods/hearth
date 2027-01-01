"""Exercise the chosen-folder ZIP contract using the synthetic HEA-823 eval."""

import asyncio
from pathlib import Path

import yaml

from hearth_nb_dev.eval.data_export_fixture import use_data_export_eval_fixture


def test_chosen_folder_exports_mac_check_settings_only_when_requested(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    dataset = Path(__file__).resolve().parents[2] / "evals/features/hea823-mac-check-settings-export.yaml"
    [case] = yaml.safe_load(dataset.read_text(encoding="utf-8"))["cases"]
    with use_data_export_eval_fixture(case["metadata"]) as replay:
        asyncio.run(replay(None, None, "823"))
